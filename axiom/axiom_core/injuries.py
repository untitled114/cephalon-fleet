"""The injury report as Axiom reads it: who on the newest report isn't Active or Healthy."""

import logging

from . import db
from .clock import eastern_today

log = logging.getLogger("axiom.injuries")


def _unavailable(title: str, error: db.QueryError) -> str:
    log.error(f"{title} unavailable: {error}")
    return f"{title}: unavailable (could not read {error.schema})"


def injury_section() -> str:
    """Every player the newest injury report (as of today) gives a status other than Active or
    Healthy, by team.

    The whole report: every row of it shares one date, so a row limit would drop players at
    random.
    """
    try:
        rows = db.execute_query(
            "intel",
            """
            SELECT ir.player_id, ir.status, ir.injury_type,
                   ir.expected_return, ir.report_date
            FROM intelligence.injury_report ir
            WHERE ir.report_date = (
                SELECT MAX(report_date) FROM intelligence.injury_report WHERE report_date <= %s
            )
              AND ir.status NOT IN ('Active', 'Healthy')
            ORDER BY ir.player_id
            """,
            (eastern_today(),),
        )
        if not rows:
            return ""

        # Names and current teams: the profile's team, else the latest game log's.
        player_ids = [r["player_id"] for r in rows]
        placeholders = ",".join(["%s"] * len(player_ids))
        profiles = db.execute_query(
            "players",
            f"""
            SELECT DISTINCT ON (pp.player_id)
                pp.player_id, pp.full_name,
                COALESCE(NULLIF(pp.team_abbrev, ''), pgl.team_abbrev) AS team_abbrev
            FROM players.player_profile pp
            LEFT JOIN players.player_game_logs pgl ON pp.player_id = pgl.player_id
            WHERE pp.player_id IN ({placeholders})
            ORDER BY pp.player_id, pgl.game_date DESC NULLS LAST
            """,
            tuple(player_ids),
        )
    except db.QueryError as error:
        return _unavailable("INJURY REPORT", error)

    by_id = {p["player_id"]: p for p in profiles}
    by_team: dict[str, list[str]] = {}
    for r in rows:
        profile = by_id.get(r["player_id"], {})
        name = profile.get("full_name") or f"#{r['player_id']}"
        detail = f"{name}: {r.get('status', '?')}"
        if r.get("injury_type"):
            detail += f" ({r['injury_type']})"
        by_team.setdefault(profile.get("team_abbrev") or "?", []).append(detail)

    parts = [f"INJURY REPORT ({len(rows)} players):"]
    parts += [f"  {team}: {'; '.join(by_team[team])}" for team in sorted(by_team)]
    return "\n".join(parts)
