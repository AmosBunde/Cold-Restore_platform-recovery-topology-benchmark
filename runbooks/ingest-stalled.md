# IngestStalled

**What it means.** No ticks have been written for five minutes, or the newest tick is
more than two minutes old. Bars and events are going stale. Nothing downstream will
error; it will be silently out of date, which is worse.

**Check, in this order.**

1. Is the feed itself up? `curl -s https://api.kraken.com/0/public/SystemStatus`. If the
   exchange is in maintenance, there is nothing to fix. Note the window and wait.
2. Is the service reconnecting? `rate(ingest_reconnects_total[5m])` above zero means it
   cannot hold a connection: look at `docker compose logs --since 10m ingest`.
3. Can it write? An insert failure shows in the same log. The usual causes are the
   database being down (go to `restore-database.md`) and a full disk
   (`docker exec cr-db-1 df -h /var/lib/postgresql/data /archive`). A full archive
   volume stops the database from recycling its log, and then fills the data volume too.

**The gap.** Ticks missed while the service was down are not fetched again by the
websocket. Record the gap's start and end so that research on that window knows.
