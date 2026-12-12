# Captured source responses

Real responses captured on 2026-12-09, the day Update 45 "Tau" went live (times per file, EST),
and Steam's announcements the evening before. Two elements were cut whole from each warframe.com
page: the anonymous session's `csrf-token` meta element and the error-reporting script that carries
the site's client token. Nothing else was changed, and nothing else may be hand-edited. Derive
edge-case fixtures (malformed, truncated, missing fields) from copies.

| File | Source URL | HTTP |
|---|---|---|
| `patch_notes_pc.html` | https://www.warframe.com/en/patch-notes/pc (11:33 EST, about half an hour after Tau went live) | 200 |
| `patch_notes_pc_45-0-0.html` | https://www.warframe.com/en/patch-notes/pc/45-0-0 (between 12:10 and 12:19 EST) | 200 |
| `news_en.html` | https://www.warframe.com/en/news (12:38 EST) | 200 |
| `news_kullervo-prime-access.html` | https://www.warframe.com/en/news/kullervo-prime-access (12:38 EST) | 200 |
| `steam_announcements_2026-12-08.json` | https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/?appid=230410&count=20&maxlength=0&feeds=steam_community_announcements (2026-12-08 18:00 EST; full contents, maxlength=0) | 200 |
| `official_worldstate_1310.json` | https://api.warframe.com/cdn/worldState.php (13:10 EST) | 200 |
| `wfcd_pc_1310.json` | https://api.warframestat.us/pc?language=en (13:10 EST, with `official_worldstate_1310.json`) | 200 |

Public copy: some characters in these captures are written as escapes (JSON's \uXXXX, HTML's and XML's &#N;); every file decodes to the recorded text.
