-- Modifications to neurobooth database schema associated with system enhancements

-- Adds an "environment" column to the five tables that
-- extras/copy_laptop_sessions_to_merrimac_database.py copies from the single laptop
-- system to Merrimac, so that every row records which system it came from.

-- Run it at every site, so that the tables are the same everywhere. No site name is
-- stored in the table definition: neurobooth_os v0.96.0 and later passes the
-- "environment" value from its neurobooth_os_config.yaml along with every database
-- connection, and the column's default reads it from there. A database built from a
-- schema-only dump of another site therefore never gets that site's name.

-- It can be run before or after the associated code changes are deployed, and it
-- doesn't break anything if it runs more than once. Run it while no session is in
-- progress: it gives up after 10 seconds if a table is in use, changing nothing.

-- Rows that already exist, and rows added by an older neurobooth_os, have a blank
-- environment. That is fine at most sites. To label them, run this line first in the
-- same query tab, replacing <name> with the site's own environment value:
--     SET neurobooth.environment = '<name>';
-- Rows that already have a label are never changed.

DO $$
DECLARE
    log_table text;
BEGIN
    PERFORM set_config('lock_timeout', '10s', true);

    FOREACH log_table IN ARRAY ARRAY[
        'log_session',
        'log_task',
        'log_task_param',
        'log_device_param',
        'log_sensor_file'
    ]
    LOOP
        EXECUTE format(
            'ALTER TABLE public.%I ADD COLUMN IF NOT EXISTS environment text',
            log_table
        );
        EXECUTE format(
            'ALTER TABLE public.%I ALTER COLUMN environment '
            'SET DEFAULT NULLIF(current_setting(''neurobooth.environment'', true), '''')',
            log_table
        );
        -- DEFAULT is the name that was set for this connection, or blank if none was.
        EXECUTE format(
            'UPDATE public.%I SET environment = DEFAULT WHERE environment IS NULL',
            log_table
        );
    END LOOP;
END
$$;

-- Shows the result: the number of rows per table and label.
SELECT table_name, COALESCE(environment, '(blank)') AS environment, count(*)
FROM (
    SELECT 'log_session' AS table_name, environment FROM public.log_session
    UNION ALL
    SELECT 'log_task', environment FROM public.log_task
    UNION ALL
    SELECT 'log_task_param', environment FROM public.log_task_param
    UNION ALL
    SELECT 'log_device_param', environment FROM public.log_device_param
    UNION ALL
    SELECT 'log_sensor_file', environment FROM public.log_sensor_file
) AS labelled_rows
GROUP BY 1, 2
ORDER BY 1, 2;
