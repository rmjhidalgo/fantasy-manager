"""Refresh NBA data into the database (from ESPN): schedule, players, and finished-game box scores."""

import logging
import threading
from datetime import UTC, datetime

from sqlalchemy import delete, update

from app.db import SessionLocal
from app.db.models import AppSetting, GameLog, MoveLog, NbaGame, NbaInjury, NbaPlayer, PlayerMap
from app.nba import client

log = logging.getLogger(__name__)
_lock = threading.Lock()

# Yahoo and NBA mostly share team codes; these cover the usual alternatives.
TEAM_ALIASES = {"PHO": "PHX", "GS": "GSW", "NY": "NYK", "SA": "SAS", "NO": "NOP", "UTAH": "UTA", "UTH": "UTA", "BRK": "BKN",
                "CHO": "CHA", "WSH": "WAS"}


def norm_team(code: str | None) -> str | None:
    if not code:
        return None
    code = code.upper()
    return TEAM_ALIASES.get(code, code)


def _parse_utc(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(UTC).replace(tzinfo=None)
    except ValueError:
        return None


def _set(db, key: str, value: str) -> None:
    row = db.get(AppSetting, key)
    if row is None:
        db.add(AppSetting(key=key, value=value))
    else:
        row.value = value


SOURCE = "espn"  # where NBA data comes from; a change of source replaces the stored NBA data and player links
progress: str | None = None  # what a running download is doing, for the status display


def _et_date(start: datetime | None, iso: str | None) -> str:
    from app.engine.schedule import ET

    if start is None:
        return (iso or "")[:10]
    return start.replace(tzinfo=UTC).astimezone(ET).date().isoformat()


def refresh() -> dict:
    """Download and store fresh NBA data. Returns counts for display.

    The schedule and rosters are downloaded again every time; box scores only for finished games that
    aren't stored yet (the first time: every game of the season so far, a few minutes)."""
    global progress
    with _lock:
        try:
            return _refresh()
        finally:
            progress = None


def _refresh() -> dict:
    global progress
    now = datetime.now(UTC).replace(tzinfo=None)
    year = client.season_year(now)
    season = client.season_label(year)
    progress = "Downloading the schedule and rosters"
    teams = client.fetch_teams()
    games: dict[str, NbaGame] = {}
    players: dict[int, NbaPlayer] = {}
    for t in teams:
        for g in client.fetch_team_schedule(t["id"], year):
            if g["id"] in games or not g["home"] or not g["away"]:  # knockout games whose teams aren't decided yet
                continue
            start = _parse_utc(g["date"])
            games[g["id"]] = NbaGame(
                id=g["id"], date_et=_et_date(start, g["date"]), start_utc=start if g["time_valid"] else None,
                home=norm_team(g["home"]), away=norm_team(g["away"]), status=g["status"],
                # Counts for fantasy: regular season, except the NBA Cup final
                regular_season=1 if g["season_type"] in (2, None) and g.get("counts", True) else 0,
            )
        team = norm_team(t["abbr"])
        for p in client.fetch_roster(t["id"]):
            players[p["id"]] = NbaPlayer(id=p["id"], name=p["name"], team=team, position=p["position"])

    with SessionLocal() as db:
        row = db.get(AppSetting, "nba_source")
        switching = (row.value if row else None) != SOURCE
        have = set() if switching else {gid for (gid,) in db.query(GameLog.game_id).distinct()}
    todo = sorted((g for g in games.values() if g.status == 3 and g.regular_season and g.id not in have),
                  key=lambda g: g.date_et)
    logs: list[GameLog] = []
    failed = 0
    for n, g in enumerate(todo, 1):
        progress = f"Downloading box scores: game {n} of {len(todo)}"
        try:
            rows = client.fetch_box_score(g.id)
        except client.NbaDataError as e:  # try this game again next time
            log.warning("Box score %s unavailable: %s", g.id, e)
            failed += 1
            continue
        for r in rows:
            if r["player_id"] not in players:  # played this season but not on a roster now (waived etc.)
                players[r["player_id"]] = NbaPlayer(id=r["player_id"], name=r["name"], team=norm_team(r["team"]),
                                                    position=r["position"])
            logs.append(GameLog(
                player_id=r["player_id"], game_id=g.id, date_et=g.date_et, team=norm_team(r["team"]),
                min=r.get("min", 0), pts=r.get("pts", 0), reb=r.get("reb", 0), ast=r.get("ast", 0), stl=r.get("stl", 0),
                blk=r.get("blk", 0), tov=r.get("tov", 0), fg3m=r.get("fg3m", 0), fgm=r.get("fgm", 0), fga=r.get("fga", 0),
                ftm=r.get("ftm", 0), fta=r.get("fta", 0), oreb=r.get("oreb", 0), dreb=r.get("dreb", 0), pf=r.get("pf", 0),
            ))

    progress = "Saving"
    with SessionLocal() as db:
        if switching:
            # New source, new player ids: start over, and match Yahoo players again (keeping "no NBA match" choices)
            db.execute(delete(GameLog))
            db.execute(delete(NbaInjury))
            db.execute(delete(PlayerMap).where(PlayerMap.method != "none"))
            db.execute(update(MoveLog).values(add_nba_id=None))  # old ids: move results use the Yahoo player instead
        else:  # players seen only in box scores stored earlier (e.g. waived since) stay known
            for p in db.query(NbaPlayer).all():
                if p.id not in players:
                    players[p.id] = NbaPlayer(id=p.id, name=p.name, team=p.team, position=p.position)
        db.execute(delete(NbaGame))
        db.add_all(games.values())
        db.execute(delete(NbaPlayer))
        db.add_all(players.values())
        db.add_all(logs)
        _set(db, "nba_refreshed_at", now.isoformat())
        _set(db, "nba_season", season)
        _set(db, "nba_source", SOURCE)
        db.commit()
        kept = db.query(GameLog).count()

    from app.nba.matching import match_all

    unmatched = match_all()
    try:  # injuries are a nice-to-have: without them, the Yahoo tags are used
        injuries = refresh_injuries()
    except Exception as e:
        log.warning("Injury list unavailable: %s", e)
        injuries = None
    result = {"season": season, "games": len(games), "game_logs": kept, "new_box_scores": len(todo) - failed,
              "players": len(players), "unmatched": unmatched, "injuries": injuries}
    if failed:
        result["box_scores_failed"] = failed
    log.info("NBA data refreshed: %s", result)
    return result


def refresh_injuries() -> int:
    """Replace the injury list (ESPN) and link each entry to an NBA player by name (and team when names repeat)."""
    from app.nba.matching import norm_name

    rows = client.fetch_injuries()
    with SessionLocal() as db:
        by_name: dict[str, list[NbaPlayer]] = {}
        for p in db.query(NbaPlayer).all():
            by_name.setdefault(norm_name(p.name), []).append(p)
        db.execute(delete(NbaInjury))
        ids = {p.id for p in db.query(NbaPlayer.id)}
        for r in rows:
            if r.get("espn_id") in ids:  # same source as the players: link by id
                cands = [db.get(NbaPlayer, r["espn_id"])]
            else:
                cands = by_name.get(norm_name(r["name"]), [])
            if len(cands) > 1:
                cands = [c for c in cands if c.team == norm_team(r["team"])] or cands
            db.add(NbaInjury(nba_id=cands[0].id if len(cands) == 1 else None, name=r["name"], team=norm_team(r["team"]),
                             status=r["status"], return_date=r["return_date"], injury=r["injury"], comment=r["comment"],
                             reported=r["reported"]))
        _set(db, "injuries_refreshed_at", datetime.now(UTC).replace(tzinfo=None).isoformat())
        db.commit()
    return len(rows)


# ------------------------------------------------------------------ background refresh

REFRESH_EVERY_HOURS = 3
_bg: threading.Thread | None = None
_bg_stop = threading.Event()
last_error: str | None = None


def refreshed_at() -> datetime | None:
    with SessionLocal() as db:
        row = db.get(AppSetting, "nba_refreshed_at")
        return datetime.fromisoformat(row.value) if row and row.value else None


def _loop() -> None:
    global last_error
    while not _bg_stop.is_set():
        at = refreshed_at()
        age_h = (datetime.now(UTC).replace(tzinfo=None) - at).total_seconds() / 3600 if at else None
        if age_h is None or age_h >= REFRESH_EVERY_HOURS:
            try:
                refresh()
                last_error = None
            except Exception as e:  # network problems shouldn't stop the app
                last_error = str(e)
                log.warning("NBA refresh failed: %s", e)
        _bg_stop.wait(15 * 60)


def start_background() -> None:
    global _bg
    if _bg and _bg.is_alive():
        return
    _bg_stop.clear()
    _bg = threading.Thread(target=_loop, daemon=True, name="nba-refresh")
    _bg.start()


def stop_background() -> None:
    _bg_stop.set()
