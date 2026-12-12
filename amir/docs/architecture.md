# Architecture

Why it is built this way: [architecture-and-reasoning.md](architecture-and-reasoning.md).

Amir is one Python 3.12 process: a discord.py client plus supervised background tasks on one
asyncio loop. The core holds the decisions and has no Discord imports. These cover parsing,
dedup, Baro milestones, cycle roll-forward, card building, sanitising, voice-event
classification and the greeting queue. Thin adapters connect that core to Discord (discord.py
2.7.1), HTTP (aiohttp), SQLite (aiosqlite) and FFmpeg.

## Data flow

```
 official news, 5 sources ─▶ NewsPipeline ──────────┐
                                                    ├─▶ outbox (SQLite) ─▶ OutboxWorker ─┐
 official + WFCD world state ─▶ WorldStatePoller ─┬─▶ BaroService ──────┤                │
   (+ item names: WFCD's, the official export's)  │      └─ late-stock edit ─────────────┤
                                                  ├─▶ AlertsService ────┤                │
                                                  ├─▶ RotationsService ─┘                │
                                                  │      └─ their edits and searches ────┤
                                                  └─▶ CycleService (4 living cards) ─────┤
                                                                                         ▼
 Discord voice events ─▶ classify ─▶ VoiceCompanion ─▶ VoiceAnnouncer (memory) ─▶ GatedWriter ─┬─ ON:  DiscordSender ─▶ channels
                                          │                                                    └─ OFF: previews table
                                          ├─▶ voice-follow: census ─▶ choose ─▶ VoiceSession ─▶ the busiest voice channel
                                          └─▶ GreetingQueue ─▶ Player + FFmpeg ─▶ the channel Amir is in
```

- **Pollers to outbox.** News, Baro, gift alert and weekly rotations posts are queued as rows in the
  SQLite `outbox`, keyed by a dedup key: a news item's id (the forum `guid`, the Steam `gid`, the
  in-game news entry's id, a page's slug) or canonical URL,
  `baro:{activation}:{milestone}`, `alert:{tag}:{start}:{end}:{post}` or `rotations:{week}` (a retry
  has a numbered key of its own). Each key is unique. A poll's writes commit in one
  transaction, so a crash keeps all of a poll or none of it. The first poll of a new source
  only records a baseline.
- **News sources.** Five kinds share one pipeline: the forum RSS, Steam, the patch-notes and news
  lists and the in-game news. The last three read up to `pages_per_poll` new items' own pages a
  poll, before the poll's transaction; an in-game news entry is posted only with its page's text.
  A title another source queued in the last 7 days is recorded, not posted. `SourceWatch` DMs the owner about a source
  that keeps failing, and again when it recovers.
- **Names.** The item list is cached daily; Warframe's official export is read whenever its index
  changes (checked hourly) and fills what the list lacks, blueprints named for what they build.
  A gift set waits for real names while the community feed is up; a mission type no source names
  is left out of its card, never waited for, and the owner is told once.
- **Outbox to Discord.** `OutboxWorker` delivers rows in order and retries with backoff. A row
  counts as `sent` only after Discord confirms the message. A crash during the send leaves the
  row `sending`. At the next startup `reconcile_inflight` searches the channel for the card and
  marks it sent, or requeues it. After 8 failed attempts the row is `failed`.
- **Gift alerts and weekly rotations** keep one database row per set or week, so a restart posts
  none again. Through `FollowUp` they search the channel for a post that failed before they queue it again, and
  edit the ones that are out (a set that grew or ended, Teshin's part that came late, Acrithis's
  offers). An edited weekly post's card is kept in its outbox row, so a later edit builds on it.
- **Acrithis's offers** come from a wiki page, not a feed: `AcrithisReader` asks hourly whether it
  changed and keeps the last report, and when it was last read, in memory; `RotationsService` judges
  it on each poll. The page's words are hostile until they look right: every pattern is bounded.
- **Cycles** don't go through the outbox. `CycleService` edits one stored message per world in place,
  and posts a card only when its message is missing.
- **Voice.** `classify` turns a voice-state change, in any voice channel, into a join, a leave,
  a move between two channels, or nothing. The companion then does three independent things:
  - It hands a voice-log line to the announcer: an arrival, a departure, or one line for a move.
    The line is held in memory only and never stored or logged.
  - It keeps each person's stay in voice (`StayTracker`, in memory only) and offers a greeting to
    the bounded queue when someone owed one comes into Amir's channel: 5 jobs, each dropped once
    it is 30 s old. The greeting worker never connects: it plays one clip at a time, through
    FFmpeg's loudness filter, in the channel Amir is in, to someone still there.
  - It asks **voice-follow** to decide again where Amir sits. That one background task reads a
    census of every voice channel (`read_census`: who is where, and which channels he may sit
    in) and `choose` picks the channel with a drag's pin and people in it, else the busiest
    candidate. A bigger group elsewhere must keep its lead for the settle time (30 s) while his
    own channel has people. `VoiceSession` moves him by leaving and then joining, never with
    discord.py's `move_to`, so he stays deafened; with nobody left, it leaves after 60 s.

  When Amir joins a channel, whoever there joined voice within 30 s and is owed a greeting is
  greeted; everyone there counts as met. A voice failure never blocks a text line. A moderator's
  kick (recognised from the audit log) sets a voice hold: Amir leaves voice and joins no more
  until `/amir voice reconnect` lifts it, while the voice-log lines go on. A drag pins him to its
  channel (in memory) until nobody is left there; a move into AFK pins nothing. Any other
  disconnect, he follows the crowd again, quietly.

## The publishing gate

**Every channel write goes through one `GatedWriter`.** That covers outbox posts, cycle edits,
voice-log lines, and `/amir news test` once publishing is on. `build_services` creates the only
`DiscordSender` inside that gate.

With `publishing.enabled = false`, the gate does not even keep a reference to the sender, so no
code path can reach Discord channels. The owner's operator DMs (a failing news source, a mission
type no list names) are the one exception: they go to `owner_user_id` alone, whatever the switch
says. Instead:

- An outbox row is marked `previewed`. That status is terminal, so enabling publishing later
  never replays it.
- The would-be post is stored in the `previews` table, which `scripts/render_previews.py
  --from-db` can render.
- Voice-log lines are dropped and logged without any identity.

The switch is read once at startup. Turning it on is a config change plus a deploy, which
recreates the container (`--force-recreate`).

## Module map (`src/amir/`)

| Package | Responsibility |
|---|---|
| `__main__.py`, `health.py` | Entry point, `--check-config`, signal handling; Docker heartbeat check |
| `config/` | Pydantic settings from TOML; the token only from `DISCORD_TOKEN` |
| `logging/` | JSON lines to stdout, `America/New_York` timestamps, token redaction |
| `storage/` | SQLite (WAL), versioned migrations, repositories (parameterised SQL only) |
| `net/` | `HttpFetcher`: timeouts, retries, ETag/Last-Modified, body-size cap, User-Agent |
| `publishing/` | `Card` and Discord limits, sanitising, `GatedWriter`, `DiscordSender`, `OutboxWorker`, `FollowUp` (`followup.py`: the searches and edits of a service's own posts) |
| `news/` | Parsers for the forum RSS, Steam, the patch-notes and news pages and the in-game news; page excerpts, URL canonicalisation, title filter, cards, `NewsPipeline`, `SourceWatch` |
| `worldstate/` | Official and WFCD parsers, `WorldStatePoller` (cycles, Baro, gift alerts, weekly rotations, item-name cache), `ExportNames` (the official export's names) |
| `baro/` | Item-name resolution, milestone schedule with catch-up, cards, `BaroService` |
| `alerts/` | Grouping alerts into sets, reward and place names, cards, `AlertsService` (one first post and at most one last call per set, edited at its end) |
| `rotations/` | Cards and `RotationsService` (one weekly post); reading and judging players' report of Acrithis's offers |
| `cycles/` | Cycle roll-forward model, cards, `CycleService` (one living card per world) |
| `voice/` | `classify`, `follow` (the census and the choice of channel), `stay` (one greeting per stay) and the rejoin window, clip library (FFmpeg-validated), queue, session, adapter (census reader, connector, player, kick detector), announcer, companion |
| `bot/` | `AmirBot` lifecycle, `TaskSupervisor` (one task per name, restart with backoff), `/amir` commands, reports |
| `persona.py` | Amir's wording for every human-facing line |

**Lifecycle.** `setup_hook` reads back any voice hold, then syncs the guild's commands (a failed
sync is logged, not fatal). The first `on_ready` settles interrupted sends, then the gift alert and
weekly rotations posts that may not go out any more (too late, or the feature is off; a failure is
tried twice more), scans the clips, starts each worker once and joins the biggest group quietly if
people are already in voice and no hold is in place; a gateway reconnect changes nothing. `close()` stops voice-follow and the
hold-save retry and then the workers, removes the heartbeat, leaves voice (at most 10 s), then
closes the gateway, HTTP and the database.

**Privacy.** Voice data is never written to SQLite (the voice hold is a time and a reason, with
no member data). The census, the stays and the pin live in memory only. Voice log lines carry no
member id or name, the companion's own log lines name channels only, `/amir` replies count
people per channel without naming them, and discord.py is never logged below INFO.
