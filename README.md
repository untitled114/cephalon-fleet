# Cephalon Fleet

[![ci](https://github.com/untitled114/cephalon-fleet/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/untitled114/cephalon-fleet/actions/workflows/ci.yml)

Four Python services that ingest live data, keep state, and deliver what matters through Discord:
a stream processor for live NBA games, an ingestion service for a Warframe community, the
scheduling and delivery machinery of an NBA analyst, and a monitor for hosts and services. Each
has its own tests behind a 96% coverage gate; one script defines "passing" for all four, and CI
runs it on every push. The predictions Lumen follows come from
[sport-suite](https://github.com/untitled114/sport-suite), a data platform for NBA and MLB player
statistics.

**Built with:** Python 3.11 and 3.12, asyncio, WebSockets, SQLite, discord.py, pytest, uv and
GitHub Actions.

| Service | What it does |
|---|---|
| [Lumen](lumen-bot/) | A stream processor for live NBA games: one WebSocket per tracked game plus the scoreboard's, per-game state, live pace projections and game-state signals, event-driven alerts, and a JSON-lines event log for every night. |
| [Amir](amir/) | Ingestion for a Warframe community: polls the official patch notes, news and in-game news, Steam and the game's world state, deduplicates what it reads across sources, names new content from the game's public data export, and delivers new items through a durable outbox; he also keeps live cards of the game's world cycles, posts its weekly reward rotations and limited-time gift alerts, follows voice activity and greets arrivals with recorded clips. |
| [Axiom](axiom/) | Machinery of the platform's analyst: posts claimed before they are sent, so one sender holds a post at a time, message de-duplication, a scheduler, the season and the day's games read from ESPN, the injury report read from the database, and the registry private rules plug into. |
| [Atlas](#atlas) | The platform's monitor: systemd units, disk and memory, containers and the journal, URLs, certificates and deploys, each checked on its own interval; a problem counts once it is confirmed over time, a critical one is a Discord DM at once, and the rest wait for a morning digest. |

The platform has more services than these four (see What's next). The AI layer behind the
services' conversations stays private, and so do Axiom's Discord wiring, the rules that plug into
his registry, and the checks a private add-on gives Atlas.

## Atlas

Atlas watches a host and the services on it, read-only, and tells the owner what he finds through
Discord. What he watches, whose each thing is, every threshold and how often each check runs come
from his watch list (YAML): [atlas/watch.example.yaml](atlas/watch.example.yaml) is an example
with every value given.

- **Checks.** systemd units, in the state they should be in and not restarting over and over
  (systemd's restart counter rising by the watch list's count within its window); disk and memory
  against their thresholds; the containers and the journal, from a snapshot file that a job
  running as root writes (that job is not in this repository; the test recordings show the file's
  shape); URLs that must answer with a status and, where asked, JSON fields; certificate expiry;
  and deploys seen, a deployed tree whose content hash changed. A check that cannot read its
  source says so; it never reads clean.
- **Findings confirmed over time.** A problem counts once enough failed readings fall within the
  check's window, and a confirmed one recovers only after a whole window of good readings; a fact,
  such as a certificate's expiry, confirms and recovers at once. A container that keeps going down
  reads down on one finding until a whole window passes with no down reading.
- **A DM and a morning digest.** A critical finding is a DM to the owner at once, and its
  recovery another (a unit, container or URL the watch list marks production is critical when
  down, any other a warning); everything else waits for the morning digest: the new and still
  open findings, today's games with a safe window before the first tip, a line for each watched
  unit and container, and on Mondays the week's disk growth and uptime. The owner can accept a
  finding with a reason (`accept <id> <reason>`), and it stays quiet until its condition changes.
- **The outbox and the store.** Findings, readings and the DMs they call for live in one SQLite
  file: a finding's change and its DM commit in one transaction. DMs wait in a durable outbox, are
  retried with growing waits and never dropped, and one interrupted mid-send is looked for in the
  DM history before it is sent again.
- **Scheduled runs, as a building block.** `atlas/checks/pipeline.py` finds missed, failed, late
  and stuck runs of a scheduled job from a table each run writes a row to; it compares Eastern
  slots as UTC instants, so the days the clocks change hold, and reads over a read-only, bounded
  database session. `atlas/tools/check_db_role.py` checks that a database login cannot write.
  This release ships the runs check as tested code only: the watch list does not configure it,
  so Atlas does not run it.

To run him with the example, on Python 3.12: set `ATLAS_DISCORD_TOKEN` (a Discord bot's token),
`ATLAS_OWNER_ID` (your Discord user id: his DMs go to you, and only yours reach him),
`ATLAS_DB_USER` and `ATLAS_DB_PASSWORD` (a database login; all four are required), then:

```bash
uv venv --python 3.12 .venv
uv pip sync --python .venv/bin/python atlas/requirements.txt
mkdir -p state
ATLAS_WATCH=atlas/watch.example.yaml ATLAS_STATE=state .venv/bin/python -m atlas
```

A problem with the settings stops him at start, every problem named (exit status 2). He starts in
shadow mode, each message labelled `[shadow]`; `ATLAS_SHADOW=off` drops the label.

## What's next

- **Solace**: a monitoring and briefing service: health checks on external connectors, a scheduled
  pre-open check and end-of-day reports.
- **Atlas's assistant part**: joins in a later Atlas release.

## The data engineering in it

- **Streaming ingestion with state.** Lumen keeps a WebSocket open for each game with a prediction
  still open, and one for the scoreboard, reconnects when one drops, and folds every update into
  per-game state, from which pace projections and game-state signals are derived as the games run.
- **Event logs that replay.** Each change of a tracked game is one JSON line in that night's log.
  The tests replay recorded games through the engine from those logs.
- **Polling, deduplication and transactional writes.** Amir polls each news source on its own
  interval, and the game's world state on another. A poll's fetch and parse run with no transaction
  open; then everything it learned (new items, the source's state, the posts to send) commits in one
  transaction, and items are deduplicated by their stable ids, and across sources by their titles.
- **Reference data from the authoritative source.** When the community's item list lags a game
  release, Amir names new items from the game's official data export, read only when its index
  changes. While the community's feed answers, a gift alert waits for real names rather than show
  one made from an internal code.
- **Durable delivery.** Posts wait in a SQLite outbox. One counts as sent only after Discord
  confirms it, and one interrupted mid-send is resolved at startup by looking for it in the channel
  before anything is sent again.
- **Observations confirmed over time.** Atlas's checks record readings; a finding opens only when
  enough failures fall within its window, and closes only after a whole window of good ones.
- **Real captures as fixtures.** Every fixture comes from a real source (the platform's API,
  database and streams on game nights, ESPN's public API, Warframe's official feeds, website and
  data export, the community's, a wiki page, and archived copies of the feeds). Some are cut to
  the rows a test needs, and the public copies leave a few fields out; each folder or capture has
  a note saying where and when it was recorded, and what was cut where something was. Amir's voice
  tests play NASA's public-domain recording of Neil Armstrong's first words on the Moon. Atlas's
  are recordings of a throwaway virtual machine set up for them and destroyed after (its units,
  containers, journal, database and web pages), and of two public domains' certificates.
- **Optional parts stay optional.** Lumen's conversational layer is a separate component: he loads
  it only where it's installed and runs on his rules without it, as he does here. Axiom's registry
  of rules is empty without the private add-on, and his machinery is tested without it here. Atlas
  builds only the checks his watch list configures; a private add-on can add more, and he runs and
  is tested without it here.

## How a change ships

- **One definition of passing.** `scripts/check.sh` builds each project's environment from pinned
  requirements on a uv-managed Python, runs its tests with a 96% coverage gate (a skipped test fails
  the run), then its linters, and runs shellcheck on every shell script. CI runs the same script on
  a clean checkout of each push to main, one job per stage, with its actions pinned by commit. Once
  installed (`pre-commit install`), the hooks in `.pre-commit-config.yaml` run the same linters, at
  the same versions, before each commit.
- **Scanned before it is published.** The services are developed in a private repository, and
  their public parts are exported here. Before an export is pushed, its tree is scanned for secrets
  and private details by several scanners, each proven to run on a known sample. Dependabot's
  monthly pull requests are not merged here: their updates go into the next export.
- **Gated deploys.** A deploy follows passing checks and a dry run; CI never deploys. Amir's deploy
  script stops before copying anything when the server's free disk is under its floor
  (`AMIR_MIN_FREE_GB`, 11 GB unless set), or when the config turns publishing on without
  `--allow-publishing`, and keeps the image it replaces for a rollback. His README gives the
  [backup, restore and rollback steps](amir/README.md#backup-recovery-and-rollback); a backup is a
  consistent copy taken through SQLite's online backup API while he runs.

## Running the checks

Run them from a git clone (Amir's packaging tests read the repository's git index). Needs
[uv](https://docs.astral.sh/uv/), FFmpeg (Amir's voice tests decode audio) and rsync (his deploy
script's tests).

```bash
scripts/check.sh                 # every stage
scripts/check.sh --stage amir    # or one of them
scripts/check.sh --stage lumen
scripts/check.sh --stage axiom
scripts/check.sh --stage atlas
scripts/check.sh --stage shell
```

To run the same linters before each commit: `pre-commit install`.

## Layout

```
atlas/       Atlas's monitoring, and the example watch list
axiom/       Axiom's machinery, with his README
amir/        Amir's project: his README and docs/architecture-and-reasoning.md explain it
lumen-bot/   Lumen's project, with his README
scripts/     check.sh, and the pytest plugin that fails a run on a skipped test
tests/       the tests of Axiom's machinery and of Atlas, and the captures and recordings they replay
```

## Licence

MIT: see [LICENSE](LICENSE). Captured third-party data in the test fixtures belongs to its owners:
see [amir/THIRD_PARTY.md](amir/THIRD_PARTY.md), and for Axiom's the note in
[his README](axiom/README.md#tests).
