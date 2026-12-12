# Captured source responses

Real responses: entries, keys or page elements were cut whole, entries of several copies were put under
one key where a file says so, and no value was changed (JSON escapes aside). Read on 2026-11-30, times in
America/New_York.

| Source | URL | Read |
|---|---|---|
| Official feed (Warframe) | https://api.warframe.com/cdn/worldState.php | about 11:50, then every ten minutes |
| Community feed (WFCD) | https://api.warframestat.us/pc | about 11:50, then every ten minutes |
| Community item list (WFCD) | https://api.warframestat.us/items/?only=uniqueName,name | that day |
| Mission codes (WFCD) | https://github.com/WFCD/warframe-worldstate-data, `data/missionTypes.json` | that day |
| Steam news API | https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/, app 230410, `maxlength=0` | that day |
| Warframe wiki | https://wiki.warframe.com/w/Acrithis/Current_Offerings | 2026-11-30, about 21:50 |
| Archived official feed | the Wayback Machine (web.archive.org): 138 copies of `content.warframe.com/dynamic/worldState.php` and 8 of `api.warframe.com/cdn/worldState.php`, 2023-05-06 to 2026-11-05 | that day |
| Archived community feed | the Wayback Machine: copies of the community feed | that day |

A copy's `ts` is the moment the Wayback Machine took it, in UTC (`yyyymmddhhmmss`).

## Steam announcements

- `steam_getnewsforapp_full.json`: 6 whole items with the full text of each announcement. Their BBCode
  (h2, h3, b, list, *, url, hr, img, previewyoutube and `{STEAM_CLAN_IMAGE}` image paths) is what
  `tests/news/test_steam.py` tests the structured excerpts on.
- `steam_announcements_shapes.json`: 7 whole items of the 1,000 announcements the API served
  (`count=1000`, 2017-04 to 2026-11), chosen because together they hold every way of writing those
  1,000 that the tests need: paragraphs, numbered lists, closed and empty bullets, an image whose
  address is inside its tag, an escaped bracket, text right after an image, runs of three and four links.

## Alerts and rotations

- `official_alerts_today.json`: the official feed, about 11:50, key `Alerts`
  only, all 4 entries. Cut: every other top-level key.
- `wfcd_alerts_today.json`: the community feed, same moment, key `alerts` only, all 4
  entries (ids equal the official `_id.$oid`). Cut: every other top-level key.
- `official_alerts_2024-12-12_nyx.json`: the archived copy with ts
  20241214050509 (the first copy that holds the Nyx alerts, which began 2024-12-12), key `Alerts`
  as a document, all 4 entries. Cut: every other key.
- `official_alerts_2026-01-14_dagath.json`: the archived copy ts 20260115071603, the
  Dagath alert (activation 2026-01-14), 1 entry.
- `official_alerts_2025-01_untagged.json`: the five archived alerts that have no
  `Tag` key at all, one from each of the copies ts 20250111001018, 20250116001054, 20250118001026,
  20250125001009 and 20250201001005 (the other alerts of those copies were left out). Entries
  are unedited.
- `official_alerts_with_events.json` every alert,
  unedited and in order, of three whole copies: ts 20250222001021 (3 gifts and 3 `JadeShadows`
  event alerts live at once), 20250815061311 (1 `WaterFight`) and 20261105092105 (1 gift and 3
  `RoadToTauEvent`), 11 entries under one `Alerts` key. Cut: every other key.
- `official_alerts_ends_today.json`: from the recording of 2026-11-30
  (one copy of the official feed every ten minutes), the copies of 13:57, 14:07, 14:57
  and 15:07 ET under one `copies` key: when each was read (`at`), the feed's own `Time` and all its
  `Alerts`, unedited. Two gifts ended at 14:00 and two at 15:00: a gift is gone from the first
  copy after its end. Cut: the other copies and the community feed's half.
- `circuit_2026-11-30.json`: the official feed, key `EndlessXpSchedule` only (1 week, 2026-11-30).
- `wfcd_steelpath_2026-11-30.json`: the community feed, key `steelPath` only (Teshin's rotation).
- `wfcd_alerts_2024-11-18.json`: the archived community feed copy of 20241118052913,
  key `alerts` only, all 3 entries. Their rewards have no `uniqueName` (shape `{count, type, key}`).
  Cut: every other top-level key.

## Names for alert rewards, places and missions

- `official_alerts_reward_types.json`: the 146 archived copies of the official
  feed, key `Alerts` as a document, 29 whole entries, unedited. Chosen
  greedily from the history (first copy of each alert id) until every reward path (27) and every
  mission code (14) seen in any of them appears at least once. Ids and copy ts:
  see the entries' own `_id`; the copies are ts 20230522045503 to 20261030163309.
- `items_alert_names.json`: the community item list (17,941 entries),
  110 whole entries, unedited: every entry the names test needs (the reward paths that the list
  holds, the same-tail entries that make a tail ambiguous or run together, such as
  `Orokinreactorblueprint`), `LimboHelmetTheorem` ("Limbo Neuroptics Theorem") and every node
  (`SolNode*`, `SettlementNode*`) that any alert in the archived copies sits on.
- `wfcd_mission_types.json`: WFCD warframe-worldstate-data `data/missionTypes.json` (the community
  feed's own table of 28 mission codes), whole file, unedited (its licence:
  `THIRD_PARTY.md`).

## Archived weeks

- `wfcd_rotations_archived.json`: five archived copies of the community feed (20231026084702,
  20231129230124, 20241118052913, 20250316013617 and 20250424032655) under one `copies` key: the
  copy's name, its own `timestamp`, and
  its `steelPath` and `duviriCycle` whole and unedited (`duviriCycle.choices` is the Circuit as the community
  feed had it). Cut: every other top-level key. On 2025-04-24 Teshin was at the end of his list; on
  2024-11-18 the Circuit listed `AckAndBrunt`, the one code whose name is not just its words.
- Two weeks in a row come from captures made earlier: `../2026-10-24/` (the week of 2026-10-19) and
  `../2026-10-26/`, the whole official and community feeds (`EndlessXpSchedule` and `steelPath`).

## Duviri moods

- `wfcd_duviri_live.json`: one record per mood, `{mood, source, ts, duviriCycle}`. `source` says which
  copy it came from and `ts` is the feed's own `timestamp` in it; `duviriCycle` is the entry unedited
  (id, activation, expiry, state, choices). Four come from the recording of 2026-11-30: joy at 12:16 ET,
  anger at 13:06, envy at 16:07 (the feed showed it an hour after its start) and sorrow at 17:07. Fear is
  the archived copy of 20231129230124, cut to that key. Used by `tests/cycles/test_duviri.py` and
  `tests/worldstate/test_wfcd.py`.

## One poll of both feeds

The same two captures as `official_alerts_today.json` and the others of that moment, trimmed to every top-level key a poll reads; whole keys, unedited.

- `official_poll.json`: the official feed (its own `Time` is 1796057408, 16:50:08 UTC), keys `Time`, `Alerts`,
  `VoidTraders` and `EndlessXpSchedule`. Cut: every other top-level key.
- `wfcd_poll.json`: the community feed (its own `timestamp` is 16:49:14 UTC), keys `timestamp`, `alerts`, `voidTrader`,
  `steelPath` and the four cycles Amir shows (`cetusCycle`, `vallisCycle`, `cambionCycle`, `duviriCycle`).
  Cut: every other top-level key.

## Acrithis's weekly offers

- `wiki_acrithis_current_offerings.html`: the page's content element and its "last edited" line, unedited
  (comments cut). The server's `Last-Modified` with it was `Mon, 30 Nov 2026 01:17:32 GMT`. Its licence is
  in `THIRD_PARTY.md`.

Public copy: some characters in these captures are written as escapes (JSON's \uXXXX, HTML's and XML's &#N;); every file decodes to the recorded text.
