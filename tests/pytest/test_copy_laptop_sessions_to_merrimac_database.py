"""Tests for extras/copy_laptop_sessions_to_merrimac_database.py and its migration.

Also covers the connection setting that fills the migration's ``environment`` column.

The database tests need a PostgreSQL server on which they may create (and drop)
temporary databases. They are skipped unless ``NB_TEST_DATABASE_URL`` is set, e.g.
``postgresql://postgres:PASSWORD@localhost/postgres``. Never point it at a production
server.
"""

import datetime
import os
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, NamedTuple, Optional, Sequence

import copy_laptop_sessions_to_merrimac_database as copier
import psycopg2
import pytest
from copy_laptop_sessions_to_merrimac_database import CopyError, Selection
from psycopg2.extensions import connection, make_dsn, parse_dsn
from pydantic import SecretStr

import neurobooth_os.config as cfg
from neurobooth_os.iout import metadator

SERVER_URL = os.environ.get("NB_TEST_DATABASE_URL")
needs_database = pytest.mark.skipif(
    not SERVER_URL, reason="NB_TEST_DATABASE_URL is not set"
)

MIGRATION = Path(__file__).resolve().parents[2] / copier.MIGRATION_FILE

SCHEMA = """
CREATE TABLE subject (subject_id varchar PRIMARY KEY);
CREATE TABLE log_session (
    log_session_id serial PRIMARY KEY,
    subject_id varchar,
    date date,
    collection_id text
);
CREATE TABLE log_device_param (
    id serial PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    device_id varchar NOT NULL,
    sensor_array jsonb
);
CREATE SEQUENCE task_ids;
CREATE TABLE log_task (
    log_task_id varchar PRIMARY KEY DEFAULT 'tech_log_' || nextval('task_ids'),
    task_id varchar,
    date_times timestamp[],
    subject_id varchar REFERENCES subject,
    log_session_id integer REFERENCES log_session
);
CREATE TABLE log_task_param (
    id serial PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    log_task_id varchar NOT NULL,
    task_id varchar NOT NULL,
    stim_args jsonb NOT NULL,
    log_device_ids integer[]
);
CREATE SEQUENCE sensor_file_ids;
CREATE TABLE log_sensor_file (
    log_sensor_file_id varchar PRIMARY KEY
        DEFAULT 'sens_log_' || nextval('sensor_file_ids'),
    log_task_id varchar NOT NULL REFERENCES log_task,
    true_temporal_resolution double precision,
    device_id varchar NOT NULL,
    sensor_id varchar NOT NULL,
    sensor_file_path text[],
    log_session_id integer REFERENCES log_session
);
INSERT INTO subject VALUES ('000000'), ('200001'), ('200002');
"""

DAY = datetime.date(2026, 10, 11)
NEXT_DAY = datetime.date(2026, 10, 12)


class Databases(NamedTuple):
    """The two migrated scratch databases."""

    laptop: connection
    merrimac: connection


def run_migration(conn: connection, environment: Optional[str] = None) -> None:
    """Run the migration file, first setting the site's name if one is given.

    The name stays set for the connection, as it does in a pgAdmin query tab.
    """
    with conn.cursor() as cur:
        if environment is not None:
            cur.execute("SET neurobooth.environment = %s", (environment,))
        cur.execute(MIGRATION.read_text())
    conn.commit()


def labels(conn: connection, table: str) -> List[Optional[str]]:
    """Return the environment of each row of a table, in the order of their IDs."""
    key = copier.PRIMARY_KEYS[table]
    rows = copier.query(conn, f"SELECT environment FROM {table} ORDER BY {key}")
    return [environment for (environment,) in rows]


@pytest.fixture(scope="module")
def database_urls() -> Iterator[List[str]]:
    """Create the two scratch databases; creating them is slow, so tests share them."""
    server = psycopg2.connect(SERVER_URL)
    server.autocommit = True
    names = [f"nb_test_{side}_{uuid.uuid4().hex}" for side in ("laptop", "merrimac")]
    try:
        for name in names:
            with server.cursor() as cur:
                cur.execute(f"CREATE DATABASE {name}")
        yield [make_dsn(SERVER_URL, dbname=name) for name in names]
    finally:
        for name in names:
            with server.cursor() as cur:
                cur.execute(f"DROP DATABASE IF EXISTS {name}")
        server.close()


@pytest.fixture
def unmigrated(database_urls: List[str]) -> Iterator[Databases]:
    """Reset both scratch databases to empty tables without the environment column."""
    conns = [psycopg2.connect(url) for url in database_urls]
    try:
        for conn in conns:
            with conn.cursor() as cur:
                cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
                cur.execute(SCHEMA)
            conn.commit()
        yield Databases(*conns)
    finally:
        for conn in conns:
            conn.close()


@pytest.fixture
def databases(unmigrated: Databases) -> Databases:
    """Create two migrated databases that have used the same IDs.

    Each has one two-task session: 200001 on the laptop and 200002 on Merrimac.
    """
    run_migration(unmigrated.laptop, "dod_laptop")
    run_migration(unmigrated.merrimac, "merrimac")
    add_session(unmigrated.laptop, "200001", DAY, ["MOT", "DSC"])
    add_session(unmigrated.merrimac, "200002", DAY, ["MOT", "DSC"])
    return unmigrated


def add_task(
    conn: connection,
    subject_id: str,
    day: datetime.date,
    task_id: str,
    session_id: Optional[int],
    device_ids: Sequence[int],
) -> str:
    """Add a task the way neurobooth_os does; without a session it's unfinished."""
    finished = session_id is not None
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO log_task (subject_id, log_session_id, task_id, date_times) "
            "VALUES (%s, %s, %s, %s::timestamp[]) RETURNING log_task_id",
            (
                subject_id,
                session_id,
                task_id if finished else None,
                [day] if finished else None,
            ),
        )
        log_task_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO log_task_param "
            "(created_at, log_task_id, task_id, stim_args, log_device_ids) "
            "VALUES (%s + clock_timestamp()::time, %s, %s, %s, %s)",
            (day, log_task_id, task_id, '{"b": 0.1, "a": ["é"]}', list(device_ids)),
        )
        cur.execute(
            "INSERT INTO log_sensor_file (log_task_id, true_temporal_resolution, "
            "device_id, sensor_id, sensor_file_path) VALUES (%s, %s, %s, %s, %s)",
            (
                log_task_id,
                0.1 + 0.2,
                "Mouse",
                "mouse_1",
                [f"{subject_id}_{day}/{log_task_id}_{task_id}.hdf5"],
            ),
        )
    conn.commit()
    return log_task_id


def add_session(
    conn: connection,
    subject_id: str,
    day: datetime.date,
    task_ids: Sequence[str],
    collection_id: str = "FA_adult",
) -> int:
    """Add a session with two devices and the given finished tasks."""
    device_ids = []
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO log_session (subject_id, date, collection_id) "
            "VALUES (%s, %s, %s) RETURNING log_session_id",
            (subject_id, day, collection_id),
        )
        session_id = cur.fetchone()[0]
        for device_id in ("Mouse", "Eyelink"):
            cur.execute(
                "INSERT INTO log_device_param (created_at, device_id) "
                "VALUES (%s + clock_timestamp()::time, %s) RETURNING id",
                (day, device_id),
            )
            device_ids.append(cur.fetchone()[0])
    conn.commit()
    for task_id in task_ids:
        add_task(conn, subject_id, day, task_id, session_id, device_ids)
    return session_id


def copy(
    databases: Databases,
    since: datetime.date = DAY,
    until: datetime.date = DAY,
    subjects: Optional[Sequence[str]] = None,
    **overrides: Any,
) -> Dict[str, int]:
    """Copy with --apply and a matching config unless overridden."""
    options = {"environment": "dod_laptop", "pending_task_ids": set(), "apply": True}
    options.update(overrides)
    selection = Selection(since, until, subjects)
    return copier.copy_sessions(*databases, selection, **options)


def dump(conn: connection) -> Dict[str, List[tuple]]:
    """Return every row of the copied tables."""
    return {
        table: copier.query(conn, f"SELECT * FROM {table} ORDER BY {key}")
        for table, key in copier.PRIMARY_KEYS.items()
    }


def merrimac_tasks(databases: Databases, environment: str) -> List[tuple]:
    """Return (subject, session's subject, task, devices, file) per Merrimac task."""
    return copier.query(
        databases.merrimac,
        """
        SELECT t.subject_id, s.subject_id, p.task_id,
            (SELECT array_agg(d.device_id::text ORDER BY d.id)
             FROM log_device_param d
             WHERE d.id = ANY(p.log_device_ids) AND d.environment = t.environment),
            f.sensor_file_path[1]
        FROM log_task t
        JOIN log_task_param p USING (log_task_id)
        JOIN log_sensor_file f USING (log_task_id)
        LEFT JOIN log_session s ON s.log_session_id = t.log_session_id
        WHERE t.environment = %s AND p.environment = %s AND f.environment = %s
        ORDER BY p.created_at
        """,
        (environment,) * 3,
    )


# --- SQL migration file ----------------------------------------------------------


@needs_database
def test_migration_without_a_name_leaves_rows_blank(unmigrated: Databases) -> None:
    add_session(unmigrated.laptop, "200001", DAY, ["MOT"])
    run_migration(unmigrated.laptop)
    add_session(unmigrated.laptop, "200002", DAY, ["MOT"])  # older neurobooth_os
    for table in copier.PRIMARY_KEYS:
        assert set(labels(unmigrated.laptop, table)) == {None}


@needs_database
def test_migration_with_a_name_labels_only_blank_rows(unmigrated: Databases) -> None:
    add_session(unmigrated.laptop, "200001", DAY, ["MOT"])
    run_migration(unmigrated.laptop, "first")
    with unmigrated.laptop.cursor() as cur:
        cur.execute("RESET neurobooth.environment")
    add_session(unmigrated.laptop, "200002", DAY, ["MOT"])
    assert labels(unmigrated.laptop, "log_session") == ["first", None]

    run_migration(unmigrated.laptop, "second")
    for table in copier.PRIMARY_KEYS:
        found = labels(unmigrated.laptop, table)
        half = len(found) // 2
        assert found == ["first"] * half + ["second"] * half


@needs_database
def test_no_site_name_is_stored_in_the_table_definition(unmigrated: Databases) -> None:
    """Otherwise a schema-only dump would give a new site the old site's name."""
    run_migration(unmigrated.laptop, "merrimac")
    defaults = copier.query(
        unmigrated.laptop,
        "SELECT table_name, column_default FROM information_schema.columns "
        "WHERE column_name = 'environment'",
    )
    assert {table for table, _ in defaults} == set(copier.PRIMARY_KEYS)
    assert not any("merrimac" in default for _, default in defaults)


# --- neurobooth_os passing its environment to the database -----------------------


def use_config(
    monkeypatch: pytest.MonkeyPatch, environment: str, **database: Any
) -> None:
    """Make neurobooth_os use this environment and local database."""
    settings = {"ssh_tunnel": False, "host": "localhost", "port": 5432, **database}
    monkeypatch.setattr(
        cfg,
        "neurobooth_config",
        SimpleNamespace(environment=environment, database=SimpleNamespace(**settings)),
    )


@needs_database
@pytest.mark.parametrize("environment", ["alabama", "two words", r"back\slash"])
def test_neurobooth_os_rows_are_labelled_from_its_config(
    unmigrated: Databases, monkeypatch: pytest.MonkeyPatch, environment: str
) -> None:
    run_migration(unmigrated.laptop, "another_site")
    dsn = parse_dsn(SERVER_URL)
    use_config(
        monkeypatch,
        environment,
        host=dsn["host"],
        port=dsn.get("port", 5432),
        user=dsn["user"],
        password=SecretStr(dsn["password"]),
        dbname=unmigrated.laptop.info.dbname,
    )
    with metadator.get_database_connection() as conn:
        metadator.make_new_task_row(conn, "200001")
    assert labels(unmigrated.laptop, "log_task") == [environment]


def test_connection_setting_is_passed_without_a_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_config(
        monkeypatch, "ctru", user="u", password=SecretStr("p"), dbname="neurobooth"
    )
    passed: Dict[str, Any] = {}

    def fake_connect(**kwargs: Any) -> SimpleNamespace:
        passed.update(kwargs)
        return SimpleNamespace(closed=True)

    monkeypatch.setattr(metadator.psycopg2, "connect", fake_connect)
    metadator.get_database_connection().close()
    assert passed["options"] == "-c neurobooth.environment=ctru"
    assert passed["database"] == "neurobooth"


# --- Copying ---------------------------------------------------------------------


@needs_database
def test_rows_are_linked_correctly_despite_clashing_ids(databases: Databases) -> None:
    before = dump(databases.merrimac)
    assert before["log_task"][0][0] == dump(databases.laptop)["log_task"][0][0]

    counts = copy(databases)

    assert counts == {
        "log_session": 1,
        "log_device_param": 2,
        "log_task": 2,
        "log_task_param": 2,
        "log_sensor_file": 2,
    }
    devices = ["Mouse", "Eyelink"]
    assert merrimac_tasks(databases, "dod_laptop") == [
        ("200001", "200001", "MOT", devices, "200001_2026-10-11/tech_log_1_MOT.hdf5"),
        ("200001", "200001", "DSC", devices, "200001_2026-10-11/tech_log_2_DSC.hdf5"),
    ]
    after = dump(databases.merrimac)
    for table, rows in before.items():
        assert after[table][: len(rows)] == rows, "existing rows must not change"


@needs_database
def test_values_are_copied_exactly(databases: Databases) -> None:
    copy(databases)
    sql = (
        "SELECT p.created_at, p.stim_args::text, t.date_times, "
        "f.true_temporal_resolution FROM log_task_param p "
        "JOIN log_task t USING (log_task_id) JOIN log_sensor_file f "
        "USING (log_task_id) WHERE t.environment = 'dod_laptop' ORDER BY 1"
    )
    copied = copier.query(databases.merrimac, sql)
    assert copied == copier.query(databases.laptop, sql)
    assert copied[0][3] == 0.1 + 0.2


@needs_database
def test_second_run_copies_nothing(databases: Databases) -> None:
    copy(databases)
    before = dump(databases.merrimac)
    assert set(copy(databases).values()) == {0}
    assert dump(databases.merrimac) == before


@needs_database
def test_later_run_copies_only_the_newer_session(databases: Databases) -> None:
    copy(databases)
    add_session(databases.laptop, "200002", NEXT_DAY, ["MOT"])
    counts = copy(databases, until=NEXT_DAY)  # overlaps the first run's dates
    assert counts["log_session"] == counts["log_task"] == 1
    copied = [row[:3] for row in merrimac_tasks(databases, "dod_laptop")]
    assert copied == [
        ("200001", "200001", "MOT"),
        ("200001", "200001", "DSC"),
        ("200002", "200002", "MOT"),
    ]


@needs_database
def test_dry_run_works_on_a_read_only_connection(databases: Databases) -> None:
    before = dump(databases.merrimac)
    databases.merrimac.rollback()
    databases.merrimac.set_session(readonly=True)
    assert copy(databases, apply=False)["log_task"] == 2
    assert dump(databases.merrimac) == before


@needs_database
def test_unfinished_task_is_copied_without_a_session(databases: Databases) -> None:
    add_task(databases.laptop, "200001", DAY, "walking", None, [1])
    add_task(databases.laptop, "200001", NEXT_DAY, "other_day", None, [1])
    assert copy(databases)["log_task"] == 3
    copied = merrimac_tasks(databases, "dod_laptop")
    assert [row[:3] for row in copied if row[1] is None] == [
        ("200001", None, "walking")
    ]


@needs_database
def test_only_selected_subjects_are_copied(
    databases: Databases, caplog: pytest.LogCaptureFixture
) -> None:
    add_session(databases.laptop, "000000", DAY, ["MOT"])
    copy(databases, subjects=["200001"])
    copied = {row[0] for row in merrimac_tasks(databases, "dod_laptop")}
    assert copied == {"200001"}
    assert "NOT selected: ['000000']" in caplog.text


@needs_database
@pytest.mark.parametrize("merrimac_label", ["merrimac", None])
def test_shared_subject_and_date_stay_separate_with_a_warning(
    databases: Databases,
    caplog: pytest.LogCaptureFixture,
    merrimac_label: Optional[str],
) -> None:
    """Merrimac's own rows are blank until it runs neurobooth_os v0.96.0."""
    add_session(databases.laptop, "000000", DAY, ["MOT"])
    if merrimac_label is None:
        with databases.merrimac.cursor() as cur:
            cur.execute("RESET neurobooth.environment")
    add_session(databases.merrimac, "000000", DAY, ["MOT"])
    assert copy(databases, subjects=["000000"])["log_session"] == 1
    sessions = copier.query(
        databases.merrimac,
        "SELECT environment FROM log_session WHERE subject_id = '000000' ORDER BY 1",
    )
    assert sessions == [("dod_laptop",), (merrimac_label,)]
    assert "already has its own 000000_2026-10-11 session" in caplog.text


# --- Stopping without writing anything -------------------------------------------


@needs_database
@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"environment": "new_name"}, "environment=new_name"),
        ({"pending_task_ids": {"tech_log_2"}}, "still have to be split"),
        ({"subjects": ["200001", "999999"]}, "999999"),
    ],
)
def test_stops_before_writing(
    databases: Databases, overrides: Dict[str, Any], message: str
) -> None:
    before = dump(databases.merrimac)
    with pytest.raises(CopyError, match=message):
        copy(databases, **overrides)
    assert dump(databases.merrimac) == before


@needs_database
def test_stops_if_a_subject_is_missing_on_merrimac(databases: Databases) -> None:
    with databases.merrimac.cursor() as cur:
        cur.execute("DELETE FROM subject WHERE subject_id = '200001'")
    databases.merrimac.commit()
    with pytest.raises(CopyError, match="Subjects missing on Merrimac.*200001"):
        copy(databases)


@needs_database
def test_stops_if_laptop_rows_are_blank(unmigrated: Databases) -> None:
    add_session(unmigrated.laptop, "200001", DAY, ["MOT"])
    run_migration(unmigrated.laptop)
    run_migration(unmigrated.merrimac)
    with pytest.raises(CopyError, match="SET neurobooth.environment = 'dod_laptop'"):
        copy(unmigrated)


@needs_database
def test_stops_if_not_migrated(unmigrated: Databases) -> None:
    with pytest.raises(CopyError, match="no environment column in the laptop"):
        copy(unmigrated)


@needs_database
def test_failed_verification_rolls_everything_back(
    databases: Databases, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = dump(databases.merrimac)
    translate_ids = copier.translate_ids

    def link_to_wrong_devices(table: str, row: Dict, ids: Dict) -> Dict:
        translated = translate_ids(table, row, ids)
        if table == "log_task_param":
            translated["log_device_ids"] = [1, 2]  # Merrimac's own devices
        return translated

    monkeypatch.setattr(copier, "translate_ids", link_to_wrong_devices)
    with pytest.raises(CopyError, match="don't match the laptop"):
        copy(databases)
    assert dump(databases.merrimac) == before


@needs_database
@pytest.mark.parametrize(
    "column, value", [("environment", "new_name"), ("subject_id", "200002")]
)
def test_stops_if_copied_rows_were_edited_on_one_side(
    databases: Databases, column: str, value: str
) -> None:
    """A rename or relabel on one side must not make the rows look new."""
    copy(databases)
    with databases.merrimac.cursor() as cur:
        cur.execute(
            f"UPDATE log_task SET {column} = %s WHERE environment = 'dod_laptop'",
            (value,),
        )
    databases.merrimac.commit()
    before = dump(databases.merrimac)
    with pytest.raises(CopyError, match=f"already copied.*{column}"):
        copy(databases)
    assert dump(databases.merrimac) == before


# --- Without a database ----------------------------------------------------------


@pytest.mark.parametrize(
    "since, until, message",
    [(NEXT_DAY, DAY, "is after"), (DAY, NEXT_DAY, "earlier than today")],
)
def test_bad_date_ranges_are_refused(
    since: datetime.date, until: datetime.date, message: str
) -> None:
    with pytest.raises(CopyError, match=message):
        Selection(since, until).validate(today=NEXT_DAY)


def test_yesterday_is_accepted() -> None:
    Selection(DAY, DAY).validate(today=NEXT_DAY)


def test_apply_requires_subjects(capsys: pytest.CaptureFixture) -> None:
    argv = ["--since=2026-10-11", "--until=2026-10-12", "--merrimac-creds=x.json"]
    assert not copier.parse_args(argv).apply
    with pytest.raises(SystemExit):
        copier.parse_args([*argv, "--apply"])
    assert "--apply requires --subjects" in capsys.readouterr().err
    args = copier.parse_args([*argv, "--apply", "--subjects", "000000", "200001"])
    assert args.subjects == ["000000", "200001"]


def test_reference_to_a_row_that_is_not_copied_is_refused() -> None:
    row = {"log_task_id": "tech_log_1", "log_session_id": 7}
    ids = {"log_task": {"tech_log_1": "tech_log_9"}, "log_session": {}}
    with pytest.raises(CopyError, match="log_session row 7"):
        copier.translate_ids("log_task", row, ids)


def test_pending_task_ids_are_read_from_the_backlog(tmp_path: Path) -> None:
    backlog = tmp_path / "backlog.csv"
    assert copier.read_pending_task_ids(backlog) == set()
    backlog.write_text("C:/a.xdf,MOT_obs_1,tech_log_5\n\nC:/b.xdf,DSC_obs,tech_log_6\n")
    assert copier.read_pending_task_ids(backlog) == {"tech_log_5", "tech_log_6"}
