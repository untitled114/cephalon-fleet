# Axiom's machinery

Axiom is the platform's NBA analyst, a Discord bot. This folder is his machinery: when a post is due,
who may send it, whether it went out, and what the season, the schedule and the injury report say.
His Discord wiring, his conversational layer and the rules that decide what he posts stay private;
the rules plug into the registry here.

| Module | What it does |
|---|---|
| `axiom_core/claims.py` | A post is claimed in `axiom_posts` (one row per day and post type) before it is sent, so one sender holds it at a time, and records its Discord message once it is out. A send that fails before anything went out releases its own claim; one that fails part-way is recorded as sent, and the rest of it never goes out. A claim left unsent for ten minutes is taken as a sender that died, and a caller can look for its post among the DMs with `find_sent_card` before it drops it. A post can still go out twice: if its record is not written, if its send is cut off or answered with an error after Discord took it, or if its sender is slower than those ten minutes. The table's unique key on day and post type is what makes a claim; it lives in the database, and these tests, which fake the driver, do not exercise it. |
| `axiom_core/posts.py` | What has been posted, and each operator's settings: which posts they want. |
| `axiom_core/dedup.py` | Each Discord message is claimed by its id in a SQLite file, which processes with the same state folder share, and dropped when the claim can't be checked. Claims older than a day go at startup. |
| `axiom_core/operators.py` | DMs to the operators, cut to Discord's 2000-character limit at a line break, skipping anyone who switched that post off. |
| `axiom_core/jobs/__init__.py` | The scheduler: jobs on an interval or daily at an Eastern time, a catch-up when a daily one is due at startup, a wait after a daily job fails before its loop looks again (never a tight retry; what is still due then runs, anything else waits for its next day), and a memory of what this process sent today, cleared when the Eastern date changes. |
| `axiom_core/season.py` | Whether the NBA season is on, read from ESPN's own calendar (the season's windows, its game days, the last game of the Finals); when ESPN can't be read, July to September is off-season and every other month is not. |
| `axiom_core/schedule.py` | The day's games from ESPN's scoreboard: tip-off times in Eastern, clocks of games in progress, finals, and when play resumes after a break. |
| `axiom_core/injuries.py` | The newest injury report in the database: everyone it gives a status other than Active or Healthy, by team. |
| `axiom_core/rules.py` | The registry the private rules plug into, and the one thing a rule offers here: its jobs. Without the add-on the registry is empty; `require()` refuses to go on without it where a deployment sets that it must. |
| `axiom_core/db.py`, `http.py` | The doors to the database (queries on cached read-only connections in Eastern time with a statement timeout; each write, and a claim's own read, on a connection of its own) and to the web. |
| `axiom_core/clock.py`, `state.py`, `components.py` | The Eastern clock every date comes from, where his state file lives, and optional parts that are left out cleanly. |

## Settings

| Variable | What it is |
|---|---|
| `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD` | the database login; without any of the first four a connection fails like a refused one |
| `AXIOM_STATE_DIR` | the folder of `axiom.db`, where message de-duplication is kept; `~/.axiom.db` when unset |
| `AXIOM_REQUIRE_LIVE_RULES` | with `1`, `rules.require()` raises when the add-on is missing |

## Tests

```bash
scripts/check.sh --stage axiom
```

Python 3.11 with pinned versions (`requirements.txt`), a 96% coverage gate on these modules with
branches counted, then black, isort and ruff. The tests (`tests/axiom/machinery/`) replay real
captures (`tests/fixtures/axiom/machinery/`): what the platform's database answered a read-only
login and what ESPN's public API answered. The clock is set to the moment a capture is about, which
is often earlier than the moment it was recorded. Each capture is cut to the calls the machinery
makes, and its `provenance` says where it is from, when it was recorded and what was cut. A query or
request no capture recorded fails the test (`tests/axiom/replay.py`). One capture holds a write, the
settings Axiom would have saved: it was recorded, not made. Failures (Discord's documented refusals,
a database that's down, an answer cut off half-way) are injected around the real answers, and the
Discord ids are the examples from Discord's documentation.

What ESPN answered in those captures, and the notes in the injury reports (the text of ESPN's injury
feed, cut to 100 characters when they were stored), belong to their owners: they are here to test
against and are not covered by the repository's licence.
