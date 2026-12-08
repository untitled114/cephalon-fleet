# Recordings for Atlas's public tests

Each folder here holds the recordings of one day, made on a throwaway virtual machine set up
only for them and destroyed after: real readings of real units, containers, a database and a
timer, with the failures injected on purpose that its `provenance.json` lists. That file also
gives the machine, the settings, the timeline, and every file with its sha256 and what made it.
Times are ISO 8601 with their Eastern offset.

- `systemctl_show/<unit>.txt`: `systemctl show <unit> -p P ...` with exactly the properties
  Atlas's units check asks for (`atlas.checks.units.PROPERTIES`), one `Key=Value` per line;
  parse it with `atlas.checks.units.parse_show`. A timer has no `NRestarts` or `ExecMainStatus`.
  This is the first moment; `systemctl_show/later/<unit>.txt` is the same at the later one, and
  `systemctl_show/taken_at.json` is `{"first": time, "later": time}`.
- `snapshots/<n>.json`, n = 1, 2, ... in time order (sort by the number, not as text): the
  snapshot file the root job wrote, with `taken_at`, `docker` and `journal` only. `docker` is
  `{"ok": true, "containers": [{"name", "state", "health"}]}`, `journal` is `{"ok": true,
  "bytes": int, "cap": text}`.
- `statvfs.json`: `{mount: {"bsize", "blocks", "bfree", "bavail"}}`, the `os.statvfs` fields
  without `f_`; `f_frsize` equals `f_bsize` on every mount.
- `meminfo.txt`: `/proc/meminfo` as read in the machine.
- `deployed_hashes.json`: `{"before": {tree: {"files", "sha256"}}, "after": {...}, "read_at":
  {"before": time, "after": time}}`, by `atlas.checks.deploys.tree_hash`.
- `runs.json`: `read_at`, `since`, `query` (`RunsTable.query()`), `columns`, `statuses`, `slots`
  (`[{"slot", "at": "HH:MM"}]`, the timer's schedule) and `rows`, each `{"id", "day", "slot",
  "kind", "started", "status", "duration_s"}` as `PgRunReader` returned them (dates and times as
  ISO text; `duration_s` null while running).
- `db_role/<role>.json`: `role`, `read_at`, `settings` (the `ATLAS_DB_*` variables but the
  password), `answers` (every query the tool sent, in order: `{"sql", "row"}` or `{"sql",
  "error"}`), `printed` (the JSON the tool printed) and `exit` (its exit code).
- `web/page.json` (the page, `/`) and `web/error.json` (`/broken`): `{"url", "fetched_at",
  "status", "body"}` as `atlas.checks.web.default_fetch` returned them.
- `certs.json`: `{domain: {"notAfter", "read_at"}}` for public domains, `notAfter` as
  `atlas.checks.web.default_cert_reader` read it.
