"""Download NBA data from ESPN's public JSON (the same source as the injury list).

- teams and each team's season schedule (game times, status)
- each team's roster (players with ESPN's position: G, F or C)
- the box score of each finished game

(NBA.com's own data servers started refusing direct downloads in November 2026.)
Everything is fetched from this PC's own internet connection, a few requests at a time.
"""

import re
import time
from datetime import datetime

import httpx

BASE = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
INJURIES_URL = f"{BASE}/injuries"
HEADERS = {"User-Agent": "FantasyManager (personal fantasy basketball tool)", "Accept": "application/json"}
PAUSE = 0.15  # seconds between requests, to be gentle on ESPN's servers

_STATES = {"pre": 1, "in": 2, "post": 3}


class NbaDataError(RuntimeError):
    pass


_http: httpx.Client | None = None


def _get(url: str, params: dict | None = None, tries: int = 3) -> dict:
    global _http
    if _http is None:
        _http = httpx.Client(headers=HEADERS, timeout=60)
    last: Exception | None = None
    for attempt in range(tries):
        try:
            r = _http.get(url, params=params)
            if r.status_code == 200:
                time.sleep(PAUSE)
                return r.json()
            last = NbaDataError(f"{url} answered HTTP {r.status_code}")
        except (httpx.HTTPError, ValueError) as e:
            last = e
        time.sleep(2 * (attempt + 1))
    raise NbaDataError(f"Couldn't download NBA data from {url}: {last}")


def season_year(now: datetime) -> int:
    """ESPN names a season by the year it ends: 2026-27 is 2027."""
    return now.year + 1 if now.month >= 8 else now.year


def season_label(year: int) -> str:
    return f"{year - 1}-{str(year)[2:]}"


# ------------------------------------------------------------------ teams and schedule

def fetch_teams() -> list[dict]:
    """[{id, abbr}] for the 30 teams (ESPN's codes, e.g. GS, NY, UTAH)."""
    data = _get(f"{BASE}/teams")
    return [{"id": t["team"]["id"], "abbr": t["team"]["abbreviation"]}
            for t in data["sports"][0]["leagues"][0]["teams"]]


def parse_schedule(data: dict) -> list[dict]:
    out = []
    for e in data.get("events", []):
        c = (e.get("competitions") or [{}])[0]
        teams = {x.get("homeAway"): (x.get("team") or {}).get("abbreviation") for x in c.get("competitors", [])}
        stype = ((c.get("status") or {}).get("type")) or {}
        if stype.get("name") in ("STATUS_POSTPONED", "STATUS_CANCELED", "STATUS_SUSPENDED"):
            continue  # not played on this date (a rescheduled game shows up with its new date)
        state = stype.get("state", "pre")
        notes = " ".join(n.get("headline") or "" for n in c.get("notes") or [])
        # The NBA Cup final is listed as a regular-season game, but it doesn't count (NBA or Yahoo fantasy).
        # Group and knockout games (quarterfinals, semifinals) do count.
        cup_final = (c.get("type") or {}).get("abbreviation") == "CC" or "Cup Championship" in notes
        out.append({
            "id": str(e["id"]),
            "date": e.get("date") or c.get("date"),
            "time_valid": bool(c.get("timeValid", e.get("timeValid", True))),
            "home": teams.get("home"),
            "away": teams.get("away"),
            "status": _STATES.get(state, 1),
            "season_type": (e.get("seasonType") or {}).get("type"),
            "counts": not cup_final,
        })
    return out


def fetch_team_schedule(team_id: str, season: int) -> list[dict]:
    """The team's regular-season games: [{id, date (UTC ISO), time_valid, home, away, status 1/2/3, season_type,
    counts (False for the NBA Cup final)}]."""
    return parse_schedule(_get(f"{BASE}/teams/{team_id}/schedule", {"season": season, "seasontype": 2}))


def fetch_roster(team_id: str) -> list[dict]:
    """[{id, name, position}] for the players on a team now."""
    data = _get(f"{BASE}/teams/{team_id}/roster")
    return [{"id": int(a["id"]), "name": a.get("displayName") or "", "position": (a.get("position") or {}).get("abbreviation")}
            for a in data.get("athletes", [])]


# ------------------------------------------------------------------ box scores

_KEYS = {
    "minutes": "min", "points": "pts", "rebounds": "reb", "assists": "ast", "steals": "stl", "blocks": "blk",
    "turnovers": "tov", "offensiveRebounds": "oreb", "defensiveRebounds": "dreb", "fouls": "pf",
    "fieldGoalsMade-fieldGoalsAttempted": ("fgm", "fga"),
    "threePointFieldGoalsMade-threePointFieldGoalsAttempted": ("fg3m", "fg3a"),
    "freeThrowsMade-freeThrowsAttempted": ("ftm", "fta"),
}


def _num(s) -> float:
    try:
        return float(str(s).replace("+", ""))
    except ValueError:
        return 0.0


def parse_box_score(data: dict) -> list[dict]:
    """One row per player who played: {player_id, name, team, position, min, pts, reb, ...}."""
    rows = []
    for side in (data.get("boxscore") or {}).get("players", []):
        team = (side.get("team") or {}).get("abbreviation")
        for block in side.get("statistics", []):
            keys = block.get("keys") or []
            for a in block.get("athletes", []):
                stats = a.get("stats") or []
                if a.get("didNotPlay") or not stats:
                    continue
                ath = a.get("athlete") or {}
                row = {"player_id": int(ath["id"]), "name": ath.get("displayName") or "", "team": team,
                       "position": (ath.get("position") or {}).get("abbreviation")}
                for k, v in zip(keys, stats, strict=False):
                    target = _KEYS.get(k)
                    if isinstance(target, tuple):
                        made, _, att = str(v).partition("-")
                        row[target[0]], row[target[1]] = _num(made), _num(att)
                    elif target:
                        row[target] = _num(v)
                rows.append(row)
    return rows


def fetch_box_score(game_id: str) -> list[dict]:
    return parse_box_score(_get(f"{BASE}/summary", {"event": game_id}))


# ------------------------------------------------------------------ injuries

def fetch_injuries() -> list[dict]:
    """[{espn_id, name, team, status, return_date, injury, comment, reported}] for every injured player."""
    data = _get(INJURIES_URL)
    out = []
    for team in data.get("injuries", []):
        for i in team.get("injuries", []):
            a = i.get("athlete") or {}
            d = i.get("details") or {}
            injury = " - ".join(x for x in (d.get("type"), d.get("detail")) if x) or None
            m = next((re.search(r"/id/(\d+)", ln.get("href", "")) for ln in a.get("links", [])
                      if re.search(r"/id/(\d+)", ln.get("href", ""))), None)
            out.append({
                "espn_id": int(m.group(1)) if m else None,
                "name": a.get("displayName") or "",
                "team": (a.get("team") or {}).get("abbreviation"),
                "status": i.get("status") or "Out",
                "return_date": (d.get("returnDate") or "")[:10] or None,
                "injury": injury,
                "comment": i.get("shortComment"),
                "reported": (i.get("date") or "")[:10] or None,
            })
    return out
