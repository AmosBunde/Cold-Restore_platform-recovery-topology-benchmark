# Restore the database

Use this when the database is lost or damaged, or when data must be brought back to a
moment before a mistake. Every step here has been run and timed: see REPORT.md,
experiments 1 and 2.

**Decide the target first.**

- *Lost disk or host*: recover to the end of the archived log. Nothing to choose.
- *A bad write* (a wrong DELETE, a bad migration): recover to just before it. Find the
  time from the application log or the deploy record and use `recovery_target_time`, or
  a restore point if one was made (`SELECT pg_create_restore_point('before-migration')`
  belongs in every migration that rewrites data).

**Steps.**

1. Stop the services that write: `docker compose stop ingest events`.
2. Do not touch the damaged data directory. Restore into a new, empty volume.
3. Copy the base backup into it, add `recovery.signal`, and set in
   `postgresql.auto.conf`:

       restore_command = 'cp /archive/%f %p'
       recovery_target_name = '<name>'        # or recovery_target_time, or neither
       recovery_target_action = 'promote'

   `ops/pg.py:restore` does exactly this and is the code the experiments timed.
4. Start PostgreSQL on the new volume with `archive_mode=off`, so the restored instance
   cannot write into the archive it is reading.
5. Wait until `SELECT pg_is_in_recovery()` is false.
6. Check before pointing anything at it: `SELECT count(*), max(ts) FROM ticks`. Compare
   with what you expect at the target.
7. Point the services at the restored instance, switch archiving back on, and take a new
   base backup at once. The old backup belongs to the old timeline.

**Two things that fail silently.**

- A setting given on the server's command line beats `ALTER SYSTEM`. If
  `archive_command` is on the command line, changing it with `ALTER SYSTEM` does nothing
  and reports success. Check with `SHOW archive_command` and
  `SELECT last_archived_wal, failed_count FROM pg_stat_archiver`.
- If the log needed to reach the target was never archived, recovery ends with "recovery
  ended before configured recovery target was reached" and the server shuts down. The
  backup is fine; the archive is short. Recover without a target to get what there is.

**How long.** See the table in REPORT.md for the measured times by size.
