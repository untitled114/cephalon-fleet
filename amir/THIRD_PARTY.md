# Third-party data

`MISSION_NAMES` in `src/amir/alerts/names.py` and
`tests/fixtures/captured/2026-11-30/wfcd_mission_types.json` are copies of `data/missionTypes.json`
from [WFCD's warframe-worldstate-data](https://github.com/WFCD/warframe-worldstate-data), fetched on
2026-11-30, under its licence:

```
The MIT License (MIT)

Copyright (c) 2016 Matej Voboril

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

`tests/fixtures/captured/2026-11-30/wiki_acrithis_current_offerings.html` is part of the page
[Acrithis/Current Offerings](https://wiki.warframe.com/w/Acrithis/Current_Offerings) of the Warframe
wiki, by its contributors, under
[CC BY-NC-SA 3.0](https://creativecommons.org/licenses/by-nc-sa/3.0/). That licence, not the
repository's, covers this file.

The other captures in `tests/fixtures/captured/` are responses of public services: Warframe's official
feed, forum, website (patch notes and news) and public export, and its announcements on Steam
(Digital Extremes), the community feed and item list at
warframestat.us (WFCD), and copies of both feeds kept by the Wayback Machine (web.archive.org). They
are there to test against, belong to their owners and are not covered by the repository's licence.
