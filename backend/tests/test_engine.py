"""Engine tests with small made-up data (no internet, no saved pages needed)."""

import json
from datetime import date, datetime

import pytest

from app.db import SessionLocal
from app.db.models import AppSetting, GameLog, League, Matchup, NbaGame, NbaPlayer, Player, PlayerMap, RosterSlot
from app.engine.lineup import Candidate, active_slots, optimize_day
from app.engine.projections import BACK_TO_BACK_FACTOR, project_players
from app.engine.schedule import today_et
from app.engine.simulator import matchup_outlook
from app.nba import client, sync
from app.nba.matching import match_all, norm_name

SCORING = {"3PTM": 1.5, "PTS": 1.0, "REB": 1.2, "AST": 1.5, "ST": 3.0, "BLK": 3.0, "TO": -1.0}
SLOTS = ["PG", "SG", "G", "SF", "PF", "F", "C", "C", "Util", "Util", "BN", "BN", "BN", "IL", "IL"]


# ---------------------------------------------------------------- lineup optimizer

def test_active_slots_ignore_bench_and_il():
    assert active_slots(SLOTS) == ["PG", "SG", "G", "SF", "PF", "F", "C", "C", "Util", "Util"]
    assert len(active_slots(None)) == 10


def test_optimizer_respects_positions_and_picks_best():
    slots = ["PG", "C", "Util"]
    cands = [
        Candidate(1, ["PG"], 30),
        Candidate(2, ["PG"], 25),
        Candidate(3, ["C"], 20),
        Candidate(4, ["C"], 40),
        Candidate(5, ["SF"], 10),
    ]
    best = optimize_day(slots, cands)
    assert best.assignments == {1: "PG", 4: "C", 2: "Util"}
    assert best.expected == 95
    assert set(best.bench_with_game) == {3, 5}


def test_optimizer_uses_flexible_players_to_fit_more():
    # A PG/SG player must go to SG so that the PG-only player can play too.
    best = optimize_day(["PG", "SG"], [Candidate(1, ["PG", "SG"], 50), Candidate(2, ["PG"], 20)])
    assert best.assignments == {1: "SG", 2: "PG"}


def test_optimizer_skips_players_who_wont_play():
    best = optimize_day(["Util"], [Candidate(1, ["C"], 0.0)])
    assert best.assignments == {} and best.expected == 0


# ---------------------------------------------------------------- name matching

def test_norm_name():
    assert norm_name("Luka Dončić") == "luka doncic"
    assert norm_name("Jabari Smith Jr.") == "jabari smith"
    assert norm_name("De'Anthony Melton") == "deanthony melton"
    assert norm_name("Egor Dëmin") == "egor demin"


# ---------------------------------------------------------------- fake league helpers

def _log(pid, gid, day, pts, team="AAA", **kw):
    return GameLog(player_id=pid, game_id=gid, date_et=day, team=team, min=30, pts=pts, reb=kw.get("reb", 0),
                   ast=kw.get("ast", 0), stl=0, blk=0, tov=0, fg3m=0)


def _setup_league(db, now: datetime):
    db.add(League(id=1, name="Test", my_team_id=10, settings_json=json.dumps({"scoring": SCORING, "roster_positions": SLOTS})))
    db.add(AppSetting(key="active_league_id", value="1"))
    # Yahoo players: 101 (mine, team AAA), 201 (opponent, team BBB)
    db.add(Player(id=101, name="My Guy", nba_team="AAA", positions="PG", status=None, as_of=now))
    db.add(Player(id=201, name="Their Guy", nba_team="BBB", positions="C", status=None, as_of=now))
    db.add(PlayerMap(yahoo_id=101, nba_id=1, method="auto"))
    db.add(PlayerMap(yahoo_id=201, nba_id=2, method="auto"))
    db.add(RosterSlot(league_id=1, team_id=10, player_id=101, slot="PG", as_of=now))
    db.add(RosterSlot(league_id=1, team_id=20, player_id=201, slot="C", as_of=now))


@pytest.fixture
def league(fresh_db):
    now = datetime(2026, 11, 25, 15, 0)  # 10:00 US Eastern on Wed 11/25
    with SessionLocal() as db:
        _setup_league(db, now)
        # History: My Guy scores 20 then 40 (recent games count more), Their Guy steady 30.
        for i, d in enumerate(["2026-11-01", "2026-11-05", "2026-11-10"]):
            db.add(_log(1, f"h{i}", d, 20))
            db.add(_log(2, f"h{i}", d, 30, team="BBB"))
        for i, d in enumerate(["2026-11-20", "2026-11-22"]):
            db.add(_log(1, f"r{i}", d, 40))
            db.add(_log(2, f"r{i}", d, 30, team="BBB"))
        db.commit()
    return now


def test_projection_blends_recent_and_season(league):
    with SessionLocal() as db:
        proj = project_players(db, db.get(League, 1), [101, 201], date(2026, 11, 25))
    mine, theirs = proj[101], proj[201]
    assert theirs.fpts == pytest.approx(30)  # steady player: every window says 30
    # Season and last-30-days average 28; last 7 and 14 days average 40 but have only 2 games,
    # so those windows count less: (0.15*2/3*40 + 0.25*2/5*40 + 0.30*5/8*28 + 0.30*5/10*28) / total weight
    w = [0.15 * 2 / 3, 0.25 * 2 / 5, 0.30 * 5 / 8, 0.30 * 5 / 10]
    expected = (w[0] * 40 + w[1] * 40 + w[2] * 28 + w[3] * 28) / sum(w)
    assert mine.fpts == pytest.approx(expected, abs=0.01)
    assert 28 < mine.fpts < 40
    assert mine.source == "nba" and mine.games_used == 5
    assert mine.play_prob_on(True) == pytest.approx(mine.play_prob * BACK_TO_BACK_FACTOR)


def test_injury_tag_sets_chance_of_playing(league):
    with SessionLocal() as db:
        db.get(Player, 101).status = "O"
        db.commit()
        proj = project_players(db, db.get(League, 1), [101], date(2026, 11, 25))
    assert proj[101].play_prob == 0.0


def test_matchup_outlook_uses_real_results_then_simulates(league):
    now = league
    with SessionLocal() as db:
        # Week 11/23-11/29. Score saved Wed 11/25 10:00 ET: 100 vs 100.
        db.add(Matchup(league_id=1, week=6, team_id=10, opp_team_id=20, score=100, opp_score=100,
                       start_date="2026-11-23", end_date="2026-11-29", as_of=now))
        db.add(Matchup(league_id=1, week=6, team_id=20, opp_team_id=10, score=100, opp_score=100,
                       start_date="2026-11-23", end_date="2026-11-29", as_of=now))
        # Game that started BEFORE the save (already in the score): ignored.
        db.add(NbaGame(id="g0", date_et="2026-11-25", start_utc=datetime(2026, 11, 25, 14), home="AAA", away="BBB", status=3))
        # Next day: finished after the save -> real box score (My Guy 50, Their Guy 10).
        db.add(NbaGame(id="g1", date_et="2026-11-26", start_utc=datetime(2026, 11, 27, 0), home="AAA", away="BBB", status=3))
        db.add(_log(1, "g1", "2026-11-26", 50))
        db.add(_log(2, "g1", "2026-11-26", 10, team="BBB"))
        # Later: not played yet -> simulated
        db.add(NbaGame(id="g2", date_et="2026-11-28", start_utc=datetime(2026, 11, 29, 0), home="AAA", away="BBB", status=1))
        db.commit()
        o = matchup_outlook(db, db.get(League, 1), 10, now_utc=datetime(2026, 11, 27, 12))

    assert o.week == 6
    days = {d.date: d for d in o.me.days}
    assert days["2026-11-25"].lineup == {}  # g0 already counted in the saved score
    assert days["2026-11-26"].actual == 50 and days["2026-11-26"].pending == []
    assert days["2026-11-28"].pending == [101]
    assert o.me.final_expected == pytest.approx(100 + 50 + 0.97 * o.projections[101].fpts, abs=0.2)
    # Their Guy's 10-point game on 11/26 also lowers his projection for the rest of the week.
    assert o.projections[201].fpts < 30
    assert o.opp.final_expected == pytest.approx(100 + 10 + 0.97 * o.projections[201].fpts, abs=0.2)
    assert o.win_prob > 0.8  # +40 from the finished game is hard to overcome in one game
    assert o.me.games_left == 1 and o.opp.games_left == 1


def test_lineup_keeps_started_players_locked(league):
    from fastapi.testclient import TestClient

    from app.main import app

    with SessionLocal() as db:
        # A second PG on my bench; my starting PG's game has already started.
        db.add(Player(id=102, name="Bench Guy", nba_team="CCC", positions="PG", status=None))
        db.add(PlayerMap(yahoo_id=102, nba_id=3, method="auto"))
        db.add(RosterSlot(league_id=1, team_id=10, player_id=102, slot="BN"))
        for i, d in enumerate(["2026-11-20", "2026-11-22"]):
            db.add(_log(3, f"c{i}", d, 60, team="CCC"))  # Bench Guy projects far higher
        db.add(NbaGame(id="started", date_et="2026-11-24", start_utc=datetime(2026, 11, 24, 20), home="AAA", away="BBB", status=2))
        db.add(NbaGame(id="later", date_et="2026-11-24", start_utc=datetime(2099, 1, 1), home="CCC", away="DDD", status=1))
        db.commit()
    with TestClient(app) as client:
        r = client.get("/api/lineup", params={"day": "2026-11-24"}).json()
    rows = {p["player_id"]: p for p in r["players"]}
    assert rows[101]["locked"] and rows[101]["best_slot"] == "PG"  # can't be moved: game started
    assert rows[102]["best_slot"] in ("G", "Util")  # PG slot is taken by the locked player; he fits elsewhere
    assert rows[102]["change"] == "start"


def test_today_et_uses_us_eastern_dates():
    assert today_et(datetime(2026, 11, 26, 3, 0)) == date(2026, 11, 25)  # 22:00 ET the night before
    assert today_et(datetime(2026, 11, 26, 6, 0)) == date(2026, 11, 26)


# ---------------------------------------------------------------- NBA sync (downloads faked)

def _fake_espn(monkeypatch, games, boxes, rosters=None, injuries=None):
    """ESPN downloads replaced by made-up data: one team 'AAA' (ESPN id 1); counts box score downloads."""
    calls = []

    def box(gid):
        calls.append(gid)
        return boxes.get(gid, [])

    monkeypatch.setattr(client, "fetch_teams", lambda: [{"id": "1", "abbr": "AAA"}])
    monkeypatch.setattr(client, "fetch_team_schedule", lambda tid, season: games)
    monkeypatch.setattr(client, "fetch_roster", lambda tid: rosters if rosters is not None else [])
    monkeypatch.setattr(client, "fetch_box_score", box)
    monkeypatch.setattr(client, "fetch_injuries", injuries or (lambda: []))
    return calls


def _game(gid, when, status, home="AAA", away="GS"):
    return {"id": gid, "date": when, "time_valid": True, "home": home, "away": away, "status": status, "season_type": 2}


LUKA = {"player_id": 1, "name": "Luka Dončić", "team": "AAA", "position": "G", "min": 30, "pts": 10, "reb": 5, "ast": 2,
        "stl": 1, "blk": 0, "tov": 1, "fg3m": 1, "fgm": 4, "fga": 9, "ftm": 1, "fta": 2, "oreb": 1, "dreb": 4, "pf": 2}


def test_sync_keeps_finished_games_only_and_matches_players(fresh_db, monkeypatch):
    games = [_game("401", "2026-11-25T00:30Z", 3), _game("402", "2026-11-26T00:30Z", 2),
             {**_game("403", "2026-12-17T01:00Z", 1), "away": None}]  # knockout game, opponent not decided
    calls = _fake_espn(monkeypatch, games, {"401": [LUKA], "402": [LUKA]},
                       rosters=[{"id": 1, "name": "Luka Dončić", "position": "G"}])
    with SessionLocal() as db:
        db.add(Player(id=6014, name="Luka Doncic", nba_team="AAA", positions="PG,SG"))
        db.commit()

    result = sync.refresh()
    assert result["unmatched"] == 0 and result["season"] == "2026-27"
    assert calls == ["401"]  # only the finished game's box score
    with SessionLocal() as db:
        g = db.get(NbaGame, "401")
        assert (g.status, g.date_et, g.away) == (3, "2026-11-24", "GSW")  # US Eastern date; team code as NBA writes it
        assert db.get(NbaGame, "402").status == 2  # still live
        assert db.get(NbaGame, "403") is None
        assert db.query(GameLog).count() == 1
        assert db.get(PlayerMap, 6014).nba_id == 1
        assert db.get(NbaPlayer, 1).name == "Luka Dončić" and db.get(NbaPlayer, 1).position == "G"

    # Next refresh: the stored box score isn't downloaded again; the newly finished one is
    games[1]["status"] = 3
    calls.clear()
    sync.refresh()
    assert calls == ["402"]
    with SessionLocal() as db:
        assert db.query(GameLog).count() == 2


def test_switching_to_espn_replaces_old_nba_data(fresh_db, monkeypatch):
    """Data from the old source (NBA.com ids) is replaced, and Yahoo players are matched again."""
    with SessionLocal() as db:
        db.add(NbaPlayer(id=1629029, name="Luka Dončić", team="AAA"))
        db.add(GameLog(player_id=1629029, game_id="0022600001", date_et="2026-11-01", team="AAA", min=30, pts=40))
        db.add(Player(id=6014, name="Luka Doncic", nba_team="AAA", positions="PG,SG"))
        db.add(Player(id=7000, name="Nobody", nba_team="AAA", positions="C"))
        db.add(PlayerMap(yahoo_id=6014, nba_id=1629029, method="manual"))
        db.add(PlayerMap(yahoo_id=7000, nba_id=None, method="none"))  # "no NBA match" stays
        db.commit()
    _fake_espn(monkeypatch, [_game("401", "2026-11-25T00:30Z", 3)], {"401": [LUKA]})
    sync.refresh()
    with SessionLocal() as db:
        assert db.get(NbaPlayer, 1629029) is None and db.query(GameLog).count() == 1
        assert (db.get(PlayerMap, 6014).nba_id, db.get(PlayerMap, 6014).method) == (1, "auto")
        assert db.get(PlayerMap, 7000).method == "none"
        assert db.get(AppSetting, "nba_source").value == "espn"


def test_sync_works_without_injuries(fresh_db, monkeypatch):
    def fail():
        raise client.NbaDataError("down")

    _fake_espn(monkeypatch, [], {}, rosters=[{"id": 1, "name": "A B", "position": None}], injuries=fail)
    sync.refresh()
    with SessionLocal() as db:
        assert db.get(NbaPlayer, 1).position is None


def test_espn_box_score_and_schedule_parsing():
    box = {"boxscore": {"players": [{"team": {"abbreviation": "BOS"}, "statistics": [{
        "keys": ["minutes", "points", "fieldGoalsMade-fieldGoalsAttempted", "threePointFieldGoalsMade-threePointFieldGoalsAttempted",
                 "freeThrowsMade-freeThrowsAttempted", "rebounds", "assists", "turnovers", "steals", "blocks",
                 "offensiveRebounds", "defensiveRebounds", "fouls", "plusMinus"],
        "athletes": [
            {"athlete": {"id": "4065648", "displayName": "Jayson Tatum", "position": {"abbreviation": "F"}},
             "stats": ["38", "13", "6-23", "0-7", "1-1", "4", "11", "2", "0", "0", "1", "3", "3", "-5"]},
            {"athlete": {"id": "5142621", "displayName": "Bench Guy"}, "didNotPlay": True, "stats": []},
        ]}]}]}}
    rows = client.parse_box_score(box)
    assert len(rows) == 1
    t = rows[0]
    assert (t["player_id"], t["team"], t["min"], t["pts"], t["fgm"], t["fga"], t["fg3m"], t["ast"], t["tov"]) == (
        4065648, "BOS", 38, 13, 6, 23, 0, 11, 2)
    sched = {"events": [
        {"id": "1", "date": "2026-10-20T23:00Z", "seasonType": {"type": 2}, "competitions": [{
            "timeValid": True, "status": {"type": {"name": "STATUS_FINAL", "state": "post"}},
            "competitors": [{"homeAway": "home", "team": {"abbreviation": "DET"}},
                            {"homeAway": "away", "team": {"abbreviation": "BOS"}}]}]},
        {"id": "2", "date": "2026-10-22T23:00Z", "seasonType": {"type": 2}, "competitions": [{
            "status": {"type": {"name": "STATUS_POSTPONED", "state": "post"}}, "competitors": []}]},
    ]}
    sched["events"].append({"id": "3", "date": "2026-12-17T01:30Z", "seasonType": {"type": 2}, "competitions": [{
        "type": {"abbreviation": "CC"}, "notes": [{"headline": "NBA Cup Championship"}],
        "status": {"type": {"name": "STATUS_SCHEDULED", "state": "pre"}},
        "competitors": [{"homeAway": "home", "team": {"abbreviation": "SA"}}, {"homeAway": "away", "team": {"abbreviation": "NY"}}]}]})
    sched["events"].append({"id": "4", "date": "2026-12-14T00:30Z", "seasonType": {"type": 2}, "competitions": [{
        "type": {"abbreviation": "STD"}, "notes": [{"headline": "NBA Cup - Semifinals"}],
        "status": {"type": {"name": "STATUS_SCHEDULED", "state": "pre"}},
        "competitors": [{"homeAway": "home", "team": {"abbreviation": "NY"}}, {"homeAway": "away", "team": {"abbreviation": "ORL"}}]}]})
    games = client.parse_schedule(sched)
    assert games[0] == {"id": "1", "date": "2026-10-20T23:00Z", "time_valid": True, "home": "DET", "away": "BOS", "status": 3,
                        "season_type": 2, "counts": True}
    assert [(g["id"], g["counts"]) for g in games] == [("1", True), ("3", False), ("4", True)]  # Cup final doesn't count


def test_manual_match_is_kept(fresh_db):
    with SessionLocal() as db:
        db.add(NbaPlayer(id=1, name="Jalen Smith", team="CHI"))
        db.add(NbaPlayer(id=2, name="Jalen Smith Jr", team="CHI"))
        db.add(Player(id=50, name="Jalen Smith", nba_team="CHI", positions="PF,C"))
        db.add(PlayerMap(yahoo_id=50, nba_id=2, method="manual"))
        db.commit()
    match_all()
    with SessionLocal() as db:
        assert db.get(PlayerMap, 50).nba_id == 2  # automatic matching doesn't override manual choices


def test_players_from_a_new_page_are_matched_at_once(fresh_db):
    """Players first seen on a page saved after the last NBA download get their NBA stats straight away."""
    from conftest import fixture

    from sqlalchemy import select

    from app.importer.service import import_path

    with SessionLocal() as db:
        db.add(NbaPlayer(id=1630000, name="Jalen Williams", team="OKC"))
        db.add(NbaPlayer(id=1630001, name="Grayson Allen", team="PHX"))
        db.commit()
    import_path(fixture("Player List _ Fantasy"))
    with SessionLocal() as db:
        maps = {m.nba_id: m.method for m in db.scalars(select(PlayerMap))}
    assert maps == {1630000: "auto", 1630001: "auto"}


def test_nba_cup_final_doesnt_count(fresh_db, monkeypatch):
    """Yahoo counts NBA Cup group and knockout games, but not the final: no box score, not a game on the schedule."""
    from app.engine.schedule import Schedule

    games = [{**_game("501", "2026-12-14T00:30Z", 3), "counts": True},   # semifinal: counts
             {**_game("502", "2026-12-17T01:30Z", 3), "counts": False}]  # final: doesn't
    calls = _fake_espn(monkeypatch, games, {"501": [LUKA], "502": [LUKA]})
    sync.refresh()
    assert calls == ["501"]
    with SessionLocal() as db:
        assert (db.get(NbaGame, "501").regular_season, db.get(NbaGame, "502").regular_season) == (1, 0)
        sched = Schedule(db, date(2026, 12, 13), date(2026, 12, 16))
        assert sched.game("AAA", date(2026, 12, 13)) is not None and sched.game("AAA", date(2026, 12, 16)) is None
