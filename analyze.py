"""BONAFIDE AI Basketball: daily date-batched fixtures and cached historical form."""
import json
import math
import os
import statistics
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

BASE = "https://v1.basketball.api-sports.io"
KEY = os.getenv("APISPORTS_KEY", "").strip()
TIMEZONE = os.getenv("TIMEZONE", "America/Chicago")
TZ = ZoneInfo(TIMEZONE)
HISTORY_PATH = "docs/history.json"
DATA_PATH = "docs/data.json"
PERFORMANCE_PATH = "docs/performance.json"
LOOKBACK_DAYS = 28
MAX_REQUESTS_PER_RUN = 34
request_count = 0
session = requests.Session()
session.headers["x-apisports-key"] = KEY

def load(path, default):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default

def save(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, ensure_ascii=False)

def get_games(day):
    global request_count
    if request_count >= MAX_REQUESTS_PER_RUN:
        raise RuntimeError("Safe API request budget reached")
    result = session.get(
        BASE + "/games",
        params={"date": day, "timezone": TIMEZONE},
        timeout=35,
    )
    request_count += 1
    result.raise_for_status()
    body = result.json()
    if body.get("errors"):
        raise RuntimeError("Basketball API error: " + str(body["errors"]))
    return body.get("response") or []

def status(game):
    return (game.get("status") or {}).get("short", "")

def finished(game):
    return status(game) in ("FT", "AOT")

def team(game, side):
    return (game.get("teams") or {}).get(side) or {}

def points(game, side):
    value = ((game.get("scores") or {}).get(side) or {}).get("total")
    try:
        return float(value)
    except (TypeError, ValueError):
        return None

def game_key(game):
    league = game.get("league") or {}
    return str(league.get("id")), str(league.get("season"))

def slim(game):
    """Persist only fields required for predictions and settlement."""
    return {field: game.get(field) for field in
            ("id", "date", "status", "league", "teams", "scores")}

def index_games(days):
    by_team = defaultdict(list)
    by_id = {}
    for day_games in days.values():
        for game in day_games:
            if not finished(game):
                continue
            home_points, away_points = points(game, "home"), points(game, "away")
            if home_points is None or away_points is None:
                continue
            by_id[str(game.get("id"))] = game
            league_key = game_key(game)
            for side, scored, allowed in (
                ("home", home_points, away_points),
                ("away", away_points, home_points),
            ):
                team_id = team(game, side).get("id")
                if team_id is not None:
                    by_team[(league_key, str(team_id))].append(
                        (game.get("date") or "", scored, allowed, str(game.get("id")))
                    )
    for games in by_team.values():
        games.sort(key=lambda row: row[0], reverse=True)
    return by_team, by_id

def predict(game, by_team):
    league_key = game_key(game)
    home_id, away_id = team(game, "home").get("id"), team(game, "away").get("id")
    if home_id is None or away_id is None:
        return None
    cutoff = game.get("date") or ""
    home_form = [row for row in by_team.get((league_key, str(home_id)), [])
                 if row[0] < cutoff and row[3] != str(game.get("id"))][:5]
    away_form = [row for row in by_team.get((league_key, str(away_id)), [])
                 if row[0] < cutoff and row[3] != str(game.get("id"))][:5]
    if len(home_form) < 3 or len(away_form) < 3:
        return None
    h_for = statistics.mean(row[1] for row in home_form)
    h_against = statistics.mean(row[2] for row in home_form)
    a_for = statistics.mean(row[1] for row in away_form)
    a_against = statistics.mean(row[2] for row in away_form)
    home_projection = (0.55 * h_for + 0.45 * a_against) * 1.035
    away_projection = (0.55 * a_for + 0.45 * h_against) * 0.965
    diff = home_projection - away_projection
    p_home = max(0.08, min(0.92, 1 / (1 + 10 ** (-diff / 12))))
    winner_side = "Home" if p_home >= 0.5 else "Away"
    return {
        "game_id": game.get("id"),
        "date": game.get("date"),
        "league": (game.get("league") or {}).get("name") or "Basketball",
        "home": team(game, "home").get("name") or "Home",
        "away": team(game, "away").get("name") or "Away",
        "winner_pick": winner_side,
        "winner": team(game, winner_side.lower()).get("name") or winner_side,
        "home_win_probability": round(p_home * 100, 1),
        "away_win_probability": round((1 - p_home) * 100, 1),
        "confidence": round(max(p_home, 1 - p_home) * 100, 1),
        "projected_home_points": round(home_projection, 1),
        "projected_away_points": round(away_projection, 1),
        "projected_total_points": round(home_projection + away_projection, 1),
        "projected_margin": round(abs(diff), 1),
        "home_last5": len(home_form),
        "away_last5": len(away_form),
        "status": "pending",
    }

def settle(performance, games_by_id):
    for row in performance.get("predictions", []):
        if row.get("status") != "pending":
            continue
        game = games_by_id.get(str(row.get("game_id")))
        if not game:
            continue
        home, away = points(game, "home"), points(game, "away")
        if home is None or away is None or home == away:
            continue
        actual = "Home" if home > away else "Away"
        row["status"] = "won" if row.get("winner_pick") == actual else "lost"
        row["actual_home_points"] = home
        row["actual_away_points"] = away

def main():
    if not KEY:
        raise RuntimeError("Missing APISPORTS_KEY GitHub Actions secret.")
    now = datetime.now(TZ)
    today = now.date()
    today_str = today.isoformat()
    history = load(HISTORY_PATH, {"days": {}})
    days = history.get("days") or {}
    if not isinstance(days, dict):
        days = {}
    cutoff = today - timedelta(days=LOOKBACK_DAYS)
    days = {day: games for day, games in days.items()
            if cutoff.isoformat() <= day < today_str and isinstance(games, list)}

    # One API request per calendar day, shared by every competition and team.
    # Existing days are never refetched, keeping future daily runs inexpensive.
    # Cache historical results only; never cache unfinished current-day fixtures.
    for offset in range(LOOKBACK_DAYS, 0, -1):
        day = (today - timedelta(days=offset)).isoformat()
        if day in days:
            continue
        try:
            days[day] = [slim(g) for g in get_games(day)]
        except Exception as exc:
            print(f"Could not fetch historical date {day}: {exc}")
            break

    today_games = get_games(today_str)
    by_team, by_id = index_games(days)
    for game in today_games:
        if finished(game):
            by_id[str(game.get("id"))] = game

    upcoming = [g for g in today_games if status(g) == "NS"]
    candidates = [p for g in upcoming if (p := predict(g, by_team))]
    candidates.sort(key=lambda p: (p["confidence"], p["home_last5"] + p["away_last5"]), reverse=True)
    picks = candidates[:10]

    performance = load(PERFORMANCE_PATH, {"summary": {}, "predictions": []})
    settle(performance, by_id)
    known = {str(p.get("game_id")) for p in performance.get("predictions", [])}
    for p in picks:
        if str(p["game_id"]) not in known:
            performance.setdefault("predictions", []).append({
                key: p[key] for key in
                ("game_id", "date", "league", "home", "away", "winner_pick",
                 "winner", "confidence", "status")
            })
    rows = performance.get("predictions", [])
    settled = [p for p in rows if p.get("status") in ("won", "lost")]
    won = sum(p.get("status") == "won" for p in settled)
    performance["summary"] = {
        "total": len(rows),
        "settled": len(settled),
        "pending": sum(p.get("status") == "pending" for p in rows),
        "won": won,
        "lost": len(settled) - won,
        "hit_rate": round(100 * won / len(settled), 1) if settled else None,
    }
    performance["updated_at"] = now.isoformat()
    save(PERFORMANCE_PATH, performance)
    save(HISTORY_PATH, {"days": days})
    save(DATA_PATH, {
        "generated_at": now.isoformat(),
        "date": today_str,
        "fixtures_found": len(upcoming),
        "fixtures_analyzed": len(candidates),
        "api_requests_used": request_count,
        "history_days_cached": len(days),
        "picks": picks,
        "notes": [
            "Daily date-batched history is cached and reused.",
            "Up to five recent completed games from the same league and season per team.",
            "At least three completed games per team required.",
            "Model probabilities are estimates, not guarantees.",
            "No unverified bookmaker totals or spread lines are published.",
        ],
    })
    print(f"Fixtures {len(upcoming)}; qualified {len(candidates)}; "
          f"picks {len(picks)}; requests {request_count}; cached days {len(days)}")

if __name__ == "__main__":
    main()
