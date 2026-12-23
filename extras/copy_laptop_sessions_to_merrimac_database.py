"""Copy session rows from the laptop's database to the Merrimac database.

The source is the database named in this machine's neurobooth config (e.g.
``dod_neurobooth``) and is opened read-only. The target is the Merrimac production
database (``FA_study``), reached through an SSH tunnel.

Run it after the laptop has been used for participant sessions, and before copying the
data files to the Merrimac NAS: the overnight file copy looks each file up in
``log_sensor_file``.

Rules:
    - Rows are chosen by date and subject. Tasks that never finished have no session,
      so they are dated by when their ``log_task_param`` row was created.
    - Copied rows get new IDs from Merrimac's sequences, and the references between
      the tables are updated to match.
    - Rows are only ever inserted, in one transaction. Existing rows aren't changed.
    - Tasks that were already copied are skipped. They are recognized by
      ``log_task_param.created_at``, which is kept to the microsecond.

Both databases need the ``environment`` column from
``sql/migration/copy_session_to_merrimac_mod_1_v0.96.0.sql``, and the laptop rows have
to be labelled. The label is copied along, so it shows where each row came from.

Usage (dry run first, then the same dates with the subjects to copy):
    extras\\copy_laptop_sessions_to_merrimac_database.bat ^
        --since 2026-10-11 --until 2026-10-12
    extras\\copy_laptop_sessions_to_merrimac_database.bat ^
        --since 2026-10-11 --until 2026-10-12 --subjects 000000 200002 --apply
"""

import argparse
import csv
import datetime
import logging
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set

from psycopg2.extensions import connection
from psycopg2.extras import execute_values
from sync_subject_table import connect_source

import neurobooth_os.config as cfg
from neurobooth_os.iout import metadator

LOGGER = logging.getLogger("copy_laptop_sessions")

MIGRATION_FILE = "sql/migration/copy_session_to_merrimac_mod_1_v0.96.0.sql"

# The tables to copy and their primary keys, ordered so that every row is inserted
# after the rows it refers to.
PRIMARY_KEYS = {
    "log_session": "log_session_id",
    "log_device_param": "id",
    "log_task": "log_task_id",
    "log_task_param": "id",
    "log_sensor_file": "log_sensor_file_id",
}

# Columns that hold the ID (or a list of IDs) of a row in another copied table.
REFERENCES = {
    "log_task": {"log_session_id": "log_session"},
    "log_task_param": {
        "log_task_id": "log_task",
        "log_device_ids": "log_device_param",
    },
    "log_sensor_file": {
        "log_task_id": "log_task",
        "log_session_id": "log_session",
    },
}

Row = Dict[str, Any]
# Rows by table name.
TableRows = Dict[str, List[Row]]
# For each table name, the Merrimac ID of each laptop ID.
IdMap = Dict[str, Dict[Any, Any]]


class CopyError(Exception):
    """The copy can't go ahead; nothing has been written."""


@dataclass(frozen=True)
class Selection:
    """Which laptop sessions to copy.

    Attributes:
        since: First session date.
        until: Last session date (inclusive).
        subjects: Subject IDs to copy; None for everyone in the date range.
    """

    since: datetime.date
    until: datetime.date
    subjects: Optional[Sequence[str]] = None

    def validate(self, today: datetime.date) -> None:
        """Check the date range.

        Args:
            today: The current date.

        Raises:
            CopyError: If the range is backwards or includes today. Merrimac could
                still start a session with the same subject, date and collection as a
                row copied today, and ``make_session_id`` would then reuse that row.
        """
        if self.since > self.until:
            raise CopyError(f"--since {self.since} is after --until {self.until}")
        if self.until >= today:
            raise CopyError(f"--until {self.until} must be earlier than today")


# --- Reading rows ----------------------------------------------------------------


def query(conn: connection, sql: str, params: Sequence[Any] = ()) -> List[tuple]:
    """Run a SELECT and return all of its rows."""
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def column_names(conn: connection, table: str) -> List[str]:
    """Return a table's column names in order."""
    rows = query(
        conn,
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = %s ORDER BY ordinal_position",
        (table,),
    )
    return [name for (name,) in rows]


def fetch_rows(
    conn: connection, table: str, column: str, values: Sequence[Any]
) -> List[Row]:
    """Read the rows of a copied table whose ``column`` is one of ``values``.

    IDs, references and ``created_at`` are read as Python values because the script
    works with them. Everything else is read as PostgreSQL's own text form, so that it
    can be inserted again without any change.

    Args:
        conn: Database connection.
        table: Table to read.
        column: Column to filter on.
        values: Accepted values.

    Returns:
        The rows as dicts keyed by column name, ordered by ID.
    """
    if not values:
        return []
    key = PRIMARY_KEYS[table]
    native = {key, "created_at", *REFERENCES.get(table, {})}
    columns = column_names(conn, table)
    select_list = ", ".join(
        f'"{name}"' if name in native else f'"{name}"::text' for name in columns
    )
    rows = query(
        conn,
        f'SELECT {select_list} FROM {table} WHERE "{column}" = ANY(%s) ORDER BY {key}',
        (list(values),),
    )
    return [dict(zip(columns, row)) for row in rows]


def read_pending_task_ids(backlog_file: Path) -> Set[str]:
    """Read the tasks whose XDF file hasn't been split yet.

    Args:
        backlog_file: The ``split_xdf_backlog`` file, with one
            ``xdf_path,task_id,log_task_id`` line per XDF file.

    Returns:
        The ``log_task_id`` of each pending task.
    """
    if not backlog_file.exists():
        return set()
    with open(backlog_file, newline="") as f:
        rows = csv.reader(f, delimiter=",", quotechar="|")
        return {row[2] for row in rows if len(row) >= 3}


def select_laptop_rows(laptop: connection, selection: Selection) -> TableRows:
    """Read the laptop rows that belong to the selected sessions.

    Args:
        laptop: Connection to the laptop's database.
        selection: The dates and subjects to copy.

    Returns:
        The selected rows of each copied table.

    Raises:
        CopyError: If a requested subject has no rows in the date range, or a row the
            copy relies on is missing or duplicated.
    """
    dates = (selection.since, selection.until)
    session_ids = query(
        laptop,
        "SELECT log_session_id FROM log_session WHERE date BETWEEN %s AND %s",
        dates,
    )
    task_ids = query(
        laptop,
        """
        SELECT DISTINCT t.log_task_id
        FROM log_task t
        LEFT JOIN log_session s ON s.log_session_id = t.log_session_id
        LEFT JOIN log_task_param p ON p.log_task_id = t.log_task_id
        WHERE COALESCE(s.date, p.created_at::date) BETWEEN %s AND %s
        """,
        dates,
    )
    sessions = fetch_rows(
        laptop, "log_session", "log_session_id", [i for (i,) in session_ids]
    )
    tasks = fetch_rows(laptop, "log_task", "log_task_id", [i for (i,) in task_ids])

    found = {row["subject_id"] for row in sessions + tasks}
    if selection.subjects is not None:
        wanted = set(selection.subjects)
        if wanted - found:
            raise CopyError(
                f"No laptop rows from {selection.since} to {selection.until} for "
                f"subjects {sorted(wanted - found)}"
            )
        if found - wanted:
            LOGGER.warning(
                f"Also in this date range but NOT selected: {sorted(found - wanted)}"
            )
        sessions = [row for row in sessions if row["subject_id"] in wanted]
        tasks = [row for row in tasks if row["subject_id"] in wanted]

    selected_task_ids = [row["log_task_id"] for row in tasks]
    params = fetch_rows(laptop, "log_task_param", "log_task_id", selected_task_ids)
    params_per_task = Counter(row["log_task_id"] for row in params)
    unusual = [i for i in selected_task_ids if params_per_task[i] != 1]
    if unusual:
        raise CopyError(f"Tasks without exactly one log_task_param row: {unusual}")

    device_ids = {i for row in params for i in row["log_device_ids"] or []}
    devices = fetch_rows(laptop, "log_device_param", "id", sorted(device_ids))
    missing_devices = device_ids - {row["id"] for row in devices}
    if missing_devices:
        raise CopyError(f"Missing log_device_param rows: {sorted(missing_devices)}")

    return {
        "log_session": sessions,
        "log_device_param": devices,
        "log_task": tasks,
        "log_task_param": params,
        "log_sensor_file": fetch_rows(
            laptop, "log_sensor_file", "log_task_id", selected_task_ids
        ),
    }


def warn_about_unlinked_rows(laptop: connection, selection: Selection) -> None:
    """Warn about laptop rows that can't be tied to a date or a subject.

    Args:
        laptop: Connection to the laptop's database.
        selection: The dates and subjects to copy.
    """
    undated_tasks = query(
        laptop,
        """
        SELECT t.log_task_id FROM log_task t
        WHERE t.log_session_id IS NULL AND NOT EXISTS (
            SELECT 1 FROM log_task_param p WHERE p.log_task_id = t.log_task_id
        )
        """,
    )
    if undated_tasks:
        LOGGER.warning(
            f"Not copied, empty tasks without a date: {[i for (i,) in undated_tasks]}"
        )
    unused_devices = query(
        laptop,
        """
        SELECT d.id FROM log_device_param d
        WHERE d.created_at::date BETWEEN %s AND %s AND NOT EXISTS (
            SELECT 1 FROM log_task_param p WHERE d.id = ANY(p.log_device_ids)
        )
        """,
        (selection.since, selection.until),
    )
    if unused_devices:
        LOGGER.warning(
            f"Not copied, {len(unused_devices)} log_device_param rows in this date "
            "range that no task used"
        )


# --- Checks ----------------------------------------------------------------------


def check_columns(laptop: connection, merrimac: connection) -> None:
    """Check that both databases have been migrated and have the same columns.

    Args:
        laptop: Connection to the laptop's database.
        merrimac: Connection to the Merrimac database.

    Raises:
        CopyError: If a table differs or has no ``environment`` column.
    """
    for table in PRIMARY_KEYS:
        laptop_columns = column_names(laptop, table)
        merrimac_columns = column_names(merrimac, table)
        for name, columns in (
            ("laptop", laptop_columns),
            ("Merrimac", merrimac_columns),
        ):
            if "environment" not in columns:
                raise CopyError(
                    f"{table} has no environment column in the {name} database. "
                    f"Run {MIGRATION_FILE} there first."
                )
        if set(laptop_columns) != set(merrimac_columns):
            raise CopyError(
                f"{table} columns differ: laptop={laptop_columns}, "
                f"Merrimac={merrimac_columns}"
            )


def check_laptop_rows(
    rows: TableRows, environment: str, pending_task_ids: Set[str]
) -> None:
    """Check that the selected laptop rows are complete and labelled as expected.

    Args:
        rows: The selected laptop rows.
        environment: The environment name in this machine's neurobooth config.
        pending_task_ids: Tasks whose XDF file hasn't been split yet.

    Raises:
        CopyError: If a row has another environment name, or a task's sensor file rows
            aren't final because its XDF file still has to be split.
    """
    for table, table_rows in rows.items():
        labels = {row["environment"] for row in table_rows} - {environment}
        if None in labels:
            raise CopyError(
                f"Some of the laptop's {table} rows have no environment. Run "
                f"SET neurobooth.environment = '{environment}'; and then "
                f"{MIGRATION_FILE} in the laptop database to label them."
            )
        if labels:
            raise CopyError(
                f"The neurobooth config says environment={environment}, but the "
                f"laptop's {table} rows say {sorted(labels)}"
            )

    pending = pending_task_ids & {row["log_task_id"] for row in rows["log_task"]}
    if pending:
        raise CopyError(
            f"XDF files still have to be split for tasks {sorted(pending)}. "
            "Run extras/postprocess_split_xdf.bat first."
        )

    finished = {row["log_task_id"] for row in rows["log_task"] if row["task_id"]}
    without_hdf5 = {
        row["log_task_id"]
        for row in rows["log_sensor_file"]
        if row["log_task_id"] in finished
        and ".hdf5" not in (row["sensor_file_path"] or "")
    }
    if without_hdf5:
        LOGGER.warning(
            f"Finished tasks with a device that has no HDF5 file: "
            f"{sorted(without_hdf5)}"
        )


def check_subjects_exist(merrimac: connection, rows: TableRows) -> None:
    """Check that Merrimac knows every selected subject.

    Args:
        merrimac: Connection to the Merrimac database.
        rows: The selected laptop rows.

    Raises:
        CopyError: If a subject is missing from Merrimac's ``subject`` table.
    """
    subjects = {row["subject_id"] for row in rows["log_session"] + rows["log_task"]}
    known = query(
        merrimac,
        "SELECT subject_id FROM subject WHERE subject_id = ANY(%s)",
        (list(subjects),),
    )
    missing = subjects - {subject_id for (subject_id,) in known}
    if missing:
        raise CopyError(f"Subjects missing on Merrimac: {sorted(missing)}")


def warn_about_shared_folders(
    merrimac: connection, sessions: Sequence[Row], environment: str
) -> None:
    """Warn if Merrimac has its own session for one of these subjects and dates.

    Both sessions then use the same ``<subject>_<date>`` folder on the NAS. The rows
    stay separate, but the notes files have no time in their name, so copying the data
    files could replace one system's notes with the other's.

    Args:
        merrimac: Connection to the Merrimac database.
        sessions: The laptop sessions to copy.
        environment: The laptop's environment name.
    """
    recorded = query(
        merrimac,
        "SELECT DISTINCT subject_id, date::text FROM log_session "
        "WHERE environment IS DISTINCT FROM %s",
        (environment,),
    )
    shared = set(recorded) & {(row["subject_id"], row["date"]) for row in sessions}
    for subject_id, date in sorted(shared):
        LOGGER.warning(
            f"Merrimac already has its own {subject_id}_{date} session. When copying "
            "the data files, don't overwrite the *-notes.txt files in that folder."
        )


# --- Finding rows that were already copied ---------------------------------------


def match_by_created_at(
    merrimac: connection, table: str, laptop_rows: Sequence[Row], name_column: str
) -> Dict[Any, Row]:
    """Find the Merrimac copies of laptop rows by their ``created_at`` time.

    Args:
        merrimac: Connection to the Merrimac database.
        table: Table to search.
        laptop_rows: Laptop rows to look for.
        name_column: Another column that has to be the same in both rows.

    Returns:
        The Merrimac row of each laptop ID that has already been copied.

    Raises:
        CopyError: If the rows created at the same time aren't the same row.
    """
    times = [row["created_at"] for row in laptop_rows]
    merrimac_rows = {
        row["created_at"]: row
        for row in fetch_rows(merrimac, table, "created_at", times)
    }
    matches = {}
    for row in laptop_rows:
        match = merrimac_rows.get(row["created_at"])
        if match is not None:
            check_same(table, row, match, (name_column, "environment"))
            matches[row[PRIMARY_KEYS[table]]] = match
    return matches


def check_same(
    table: str, laptop_row: Row, merrimac_row: Row, columns: Sequence[str]
) -> None:
    """Check that a laptop row and its Merrimac copy agree.

    A difference means one side was edited after the copy, for example a subject ID
    that was relabelled or an environment that was renamed in only one database.

    Args:
        table: Table both rows are from.
        laptop_row: The laptop row.
        merrimac_row: The matching Merrimac row.
        columns: Columns to compare.

    Raises:
        CopyError: If a column differs.
    """
    key = PRIMARY_KEYS[table]
    for column in columns:
        if laptop_row[column] != merrimac_row[column]:
            raise CopyError(
                f"{table} row {laptop_row[key]} was already copied to Merrimac as "
                f"{merrimac_row[key]}, but {column} is {laptop_row[column]!r} on the "
                f"laptop and {merrimac_row[column]!r} on Merrimac"
            )


def find_copied_rows(merrimac: connection, rows: TableRows) -> IdMap:
    """Find which laptop rows are already on Merrimac.

    Args:
        merrimac: Connection to the Merrimac database.
        rows: The selected laptop rows.

    Returns:
        The Merrimac ID of each laptop row that has already been copied. A task's
        ``log_sensor_file`` rows were copied along with it, so they aren't included.

    Raises:
        CopyError: If a copied row no longer agrees with the laptop.
    """
    copied: IdMap = {table: {} for table in PRIMARY_KEYS}

    for laptop_id, match in match_by_created_at(
        merrimac, "log_device_param", rows["log_device_param"], "device_id"
    ).items():
        copied["log_device_param"][laptop_id] = match["id"]

    laptop_params = {row["id"]: row for row in rows["log_task_param"]}
    for laptop_id, match in match_by_created_at(
        merrimac, "log_task_param", rows["log_task_param"], "task_id"
    ).items():
        copied["log_task_param"][laptop_id] = match["id"]
        laptop_task_id = laptop_params[laptop_id]["log_task_id"]
        copied["log_task"][laptop_task_id] = match["log_task_id"]

    merrimac_tasks = {
        row["log_task_id"]: row
        for row in fetch_rows(
            merrimac, "log_task", "log_task_id", list(copied["log_task"].values())
        )
    }
    for row in rows["log_task"]:
        merrimac_id = copied["log_task"].get(row["log_task_id"])
        if merrimac_id is not None:
            check_same(
                "log_task",
                row,
                merrimac_tasks[merrimac_id],
                ("subject_id", "environment"),
            )

    # log_session has no created_at, but a system has only one row per subject, date
    # and collection (see metadator.make_session_id).
    session_key = ("subject_id", "date", "collection_id", "environment")
    subjects = {row["subject_id"] for row in rows["log_session"]}
    merrimac_sessions = {
        tuple(row[column] for column in session_key): row["log_session_id"]
        for row in fetch_rows(merrimac, "log_session", "subject_id", list(subjects))
    }
    for row in rows["log_session"]:
        merrimac_id = merrimac_sessions.get(tuple(row[col] for col in session_key))
        if merrimac_id is not None:
            copied["log_session"][row["log_session_id"]] = merrimac_id
    return copied


def find_new_rows(rows: TableRows, copied: IdMap) -> TableRows:
    """Return the laptop rows that still have to be copied.

    Args:
        rows: The selected laptop rows.
        copied: The laptop rows that are already on Merrimac.

    Returns:
        The rows to insert, by table.
    """
    new_rows = {
        table: [row for row in rows[table] if row[key] not in copied[table]]
        for table, key in PRIMARY_KEYS.items()
    }
    new_rows["log_sensor_file"] = [
        row
        for row in rows["log_sensor_file"]
        if row["log_task_id"] not in copied["log_task"]
    ]
    return new_rows


# --- Writing rows ----------------------------------------------------------------


def allocate_ids(merrimac: connection, table: str, count: int) -> List[Any]:
    """Take new IDs from the sequence that Merrimac uses for a table.

    Args:
        merrimac: Connection to the Merrimac database.
        table: Table to get IDs for.
        count: Number of IDs.

    Returns:
        The new IDs, built by the primary key's own default expression (some tables
        put a prefix such as ``tech_log_`` before the number).
    """
    ((default,),) = query(
        merrimac,
        "SELECT column_default FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = %s AND column_name = %s",
        (table, PRIMARY_KEYS[table]),
    )
    rows = query(merrimac, f"SELECT {default} FROM generate_series(1, %s)", (count,))
    return [new_id for (new_id,) in rows]


def translate_ids(table: str, row: Row, ids: IdMap) -> Row:
    """Replace a laptop row's ID and references with the Merrimac ones.

    Args:
        table: Table the row is from.
        row: The laptop row.
        ids: The Merrimac ID of each laptop ID.

    Returns:
        A copy of the row that can be inserted on Merrimac.

    Raises:
        CopyError: If the row refers to a row that isn't being copied.
    """
    key = PRIMARY_KEYS[table]
    translated = {**row, key: ids[table][row[key]]}
    for column, referenced_table in REFERENCES.get(table, {}).items():
        value = row[column]
        new_ids = ids[referenced_table]
        try:
            if isinstance(value, list):
                translated[column] = [new_ids[laptop_id] for laptop_id in value]
            elif value is not None:
                translated[column] = new_ids[value]
        except KeyError as e:
            raise CopyError(
                f"{table} row {row[key]} refers to {referenced_table} row {e}, which "
                "isn't being copied"
            ) from e
    return translated


def insert_rows(merrimac: connection, new_rows: TableRows, copied: IdMap) -> IdMap:
    """Insert laptop rows on Merrimac under new IDs, without committing.

    Args:
        merrimac: Connection to the Merrimac database.
        new_rows: The laptop rows to insert.
        copied: The Merrimac IDs of the laptop rows that are already there.

    Returns:
        The Merrimac ID of every selected laptop row, whether new or already there.
    """
    ids = {table: dict(table_ids) for table, table_ids in copied.items()}
    for table, key in PRIMARY_KEYS.items():
        rows = new_rows[table]
        if not rows:
            continue
        new_ids = allocate_ids(merrimac, table, len(rows))
        ids[table].update(zip((row[key] for row in rows), new_ids))
        columns = list(rows[0])
        column_list = ", ".join(f'"{column}"' for column in columns)
        values = [
            tuple(translate_ids(table, row, ids)[column] for column in columns)
            for row in rows
        ]
        with merrimac.cursor() as cur:
            execute_values(
                cur, f"INSERT INTO {table} ({column_list}) VALUES %s", values
            )
    return ids


def describe_tasks(conn: connection, task_ids: Sequence[str]) -> List[tuple]:
    """Describe tasks and everything linked to them without using any IDs.

    The laptop's description of a task and Merrimac's description of its copy are the
    same only if every link between the tables was carried over correctly.

    Args:
        conn: Connection to either database.
        task_ids: Tasks to describe.

    Returns:
        One tuple per task, with its session, its devices and its sensor files.
    """
    return query(
        conn,
        """
        SELECT p.created_at, p.task_id, p.environment,
            t.subject_id, t.task_id, t.date_times::text, t.environment,
            s.subject_id, s.date, s.collection_id, s.environment,
            (
                SELECT array_agg(
                    concat_ws(' ', d.device_id, d.environment,
                              to_char(d.created_at AT TIME ZONE 'UTC',
                                      'YYYY-MM-DD HH24:MI:SS.US'))
                    ORDER BY used.position)
                FROM unnest(p.log_device_ids) WITH ORDINALITY AS used (id, position)
                JOIN log_device_param d ON d.id = used.id
            ),
            (
                SELECT array_agg(file.description ORDER BY file.description)
                FROM (
                    SELECT concat_ws(' ', f.device_id, f.sensor_id, f.environment,
                                     f.sensor_file_path::text) COLLATE "C"
                               AS description
                    FROM log_sensor_file f
                    WHERE f.log_task_id = t.log_task_id
                ) file
            )
        FROM log_task t
        JOIN log_task_param p ON p.log_task_id = t.log_task_id
        LEFT JOIN log_session s ON s.log_session_id = t.log_session_id
        WHERE t.log_task_id = ANY(%s)
        ORDER BY p.created_at
        """,
        (list(task_ids),),
    )


def verify_copy(
    laptop: connection, merrimac: connection, new_rows: TableRows, ids: IdMap
) -> None:
    """Check that the inserted tasks are linked exactly as they are on the laptop.

    Args:
        laptop: Connection to the laptop's database.
        merrimac: Connection to the Merrimac database.
        new_rows: The laptop rows that were inserted.
        ids: The Merrimac ID of each laptop ID.

    Raises:
        CopyError: If any task, session, device or sensor file doesn't match.
    """
    laptop_ids = [row["log_task_id"] for row in new_rows["log_task"]]
    merrimac_ids = [ids["log_task"][laptop_id] for laptop_id in laptop_ids]
    expected = describe_tasks(laptop, laptop_ids)
    if describe_tasks(merrimac, merrimac_ids) != expected:
        raise CopyError("The copied rows don't match the laptop; rolled back")
    LOGGER.info(f"Verified the links of {len(expected)} copied tasks")


# --- Putting it together ---------------------------------------------------------


def report(rows: TableRows, new_rows: TableRows) -> None:
    """Log the selected sessions and the number of rows to copy.

    Args:
        rows: The selected laptop rows.
        new_rows: The rows that aren't on Merrimac yet.
    """
    task_counts = Counter(row["log_session_id"] for row in rows["log_task"])
    LOGGER.info("Laptop sessions:")
    for row in rows["log_session"]:
        LOGGER.info(
            f"  {row['subject_id']}_{row['date']} {row['collection_id']}: "
            f"{task_counts[row['log_session_id']]} tasks"
        )
    params = {row["log_task_id"]: row for row in rows["log_task_param"]}
    for row in rows["log_task"]:
        if row["log_session_id"] is None:
            param = params[row["log_task_id"]]
            LOGGER.info(
                f"  {row['subject_id']}_{param['created_at']:%Y-%m-%d} without a "
                f"session: unfinished task {param['task_id']}"
            )
    LOGGER.info(f"{'table':<17}{'selected':>9}{'on Merrimac':>13}{'to copy':>9}")
    for table in PRIMARY_KEYS:
        selected, new = len(rows[table]), len(new_rows[table])
        LOGGER.info(f"{table:<17}{selected:>9}{selected - new:>13}{new:>9}")


def copy_sessions(
    laptop: connection,
    merrimac: connection,
    selection: Selection,
    environment: str,
    pending_task_ids: Set[str],
    apply: bool,
) -> Dict[str, int]:
    """Copy the selected laptop sessions to Merrimac.

    Args:
        laptop: Connection to the laptop's database.
        merrimac: Connection to the Merrimac database.
        selection: The dates and subjects to copy.
        environment: The environment name in this machine's neurobooth config.
        pending_task_ids: Tasks whose XDF file hasn't been split yet.
        apply: Write the rows; if False, only report them.

    Returns:
        The number of rows per table that were copied, or that would be.

    Raises:
        CopyError: If a check fails. Nothing is written in that case.
    """
    check_columns(laptop, merrimac)
    rows = select_laptop_rows(laptop, selection)
    warn_about_unlinked_rows(laptop, selection)
    check_laptop_rows(rows, environment, pending_task_ids)
    check_subjects_exist(merrimac, rows)
    copied = find_copied_rows(merrimac, rows)
    new_rows = find_new_rows(rows, copied)
    report(rows, new_rows)
    warn_about_shared_folders(merrimac, new_rows["log_session"], environment)

    counts = {table: len(table_rows) for table, table_rows in new_rows.items()}
    total = sum(counts.values())
    if total == 0:
        LOGGER.info("Nothing to copy")
    elif not apply:
        LOGGER.info(f"Dry run: {total} rows not written (use --apply)")
    else:
        try:
            ids = insert_rows(merrimac, new_rows, copied)
            verify_copy(laptop, merrimac, new_rows, ids)
            merrimac.commit()
        except Exception:
            merrimac.rollback()
            raise
        LOGGER.info(f"Copied {total} rows")
    return counts


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    """Parse the command line.

    Args:
        argv: Arguments to parse; None for the actual command line.

    Returns:
        The parsed arguments.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--since",
        type=datetime.date.fromisoformat,
        required=True,
        help="First session date to copy (YYYY-MM-DD)",
    )
    parser.add_argument(
        "--until",
        type=datetime.date.fromisoformat,
        required=True,
        help="Last session date to copy (YYYY-MM-DD); must be earlier than today",
    )
    parser.add_argument(
        "--subjects",
        nargs="+",
        metavar="ID",
        help="Subject IDs to copy. Required with --apply; a dry run without it lists "
        "every subject in the date range",
    )
    parser.add_argument(
        "--merrimac-creds",
        type=Path,
        required=True,
        help="Credentials JSON for the Merrimac database",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write to the Merrimac database (default: dry run, report only)",
    )
    args = parser.parse_args(argv)
    if args.apply and not args.subjects:
        parser.error("--apply requires --subjects")
    return args


def run(args: argparse.Namespace) -> None:
    """Connect to both databases and copy the sessions.

    Args:
        args: The parsed command line.
    """
    selection = Selection(args.since, args.until, args.subjects)
    selection.validate(datetime.date.today())
    cfg.load_config_by_service_name("CTR", validate_paths=False)
    config = cfg.neurobooth_config

    laptop = metadator.get_database_connection()
    try:
        # One unchanging snapshot of the laptop's database for the whole run.
        laptop.set_session(isolation_level="REPEATABLE READ", readonly=True)
        merrimac = connect_source(args.merrimac_creds)
        try:
            # connect_source opens the connection read-only, and a dry run keeps it so.
            if args.apply:
                merrimac.set_session(readonly=False)
            copy_sessions(
                laptop,
                merrimac,
                selection,
                environment=config.environment,
                pending_task_ids=read_pending_task_ids(Path(config.split_xdf_backlog)),
                apply=args.apply,
            )
        finally:
            merrimac.close()
    finally:
        laptop.close()


def main() -> None:
    """Parse arguments and run the copy; exit non-zero on failure."""
    args = parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stdout,
    )
    try:
        run(args)
    except CopyError as e:
        LOGGER.error(f"Stopped, nothing was copied: {e}")
        sys.exit(1)
    except Exception:
        LOGGER.exception("Copy failed. Do a dry run to see what is on Merrimac")
        sys.exit(1)


if __name__ == "__main__":
    main()
