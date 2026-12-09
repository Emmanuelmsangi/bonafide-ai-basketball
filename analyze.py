import json
import os
import statistics
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

BASE = "https://v1.basketball.api-sports.io"
API_KEY = os.getenv("APISPORTS_KEY", "").strip()
TZ_NAME = os.getenv("TIMEZONE", "America/Chicago")
TZ = ZoneInfo(TZ_NAME)
DATA_PATH = "docs/data.json"
PERF_PATH = "docs/performance.json"
MAX_REQUESTS = 90
session = requests.Session()
session.headers.update({"x-apisports-key": API_KEY})
request_count = 0
cache = {}

def api(endpoint, params=None):
    global request_count
    key = (endpoint, tuple(sorted((params or {}).items())))
    if key in cache:
        return cache[key]
    if request_count >= MAX_REQUESTS:
        raise RuntimeError("Daily request safety limit reached.")
    response = session.get(f"{BASE}/{endpoint}", params=params or {}, timeout=25)
    request_count += 1
    response.raise_for_status()
    payload = response.json()
    errors = payload.get("errors")
    if errors:
        raise RuntimeError(str(errors))
    cache[key] = payload.get("response", [])
    return cache[key]

def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default

def write_json(path, value):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(value, f, indent=2, ensure_ascii=False)

def team_id(game, side):
    item = game.get("teams", {}).get(side) or {}
    return item.get("id")

def team_name(game, side):
    item = game.get("teams", {}).get(side) or {}
    return item.get("name") or "Unknown"

def score(game, side):
    item = game.get("scores", {}).get(side) or {}
    value = item.get("total")
    try:
        return float(value)
    except (TypeError, ValueError):
        return None

def game_date(game):
    return game.get("date") or ""

def completed(game):
    status = (game.get("status") or {}).get("short", "")
    return status in {"FT", "AOT", "AWD"}

def history_for(game, side):
    tid = team_id(game, side)
    league = game.get("league") or {}
    season = league.get("season")
    lid = league.get("id")
    if not tid or not lid or not season:
        return []
    try:
        rows = api("games", {"team": tid, "league": lid, "season": season, "timezone": TZ_NAME})
    except Exception as exc:
        print(f"History unavailable for {team_name(game, side)}: {exc}")
        return []
    output = []
    for old in rows:
        if old.get("id") == game.get("id") or not completed(old):
            continue
        home_id = team_id(old, "home")
        away_id = team_id(old, "away")
        if tid not in (home_id, away_id):
            continue
        hs, aws = score(old, "home"), score(old, "away")
        if hs is None or aws is None:
            continue
        if home_id == tid:
            output.append((game_date(old), hs, aws))
        else:
            output.append((game_date(old), aws, hs))
    output.sort(key=lambda x: x[0], reverse=True)
    return output[:5]

def averages(rows):
    return (statistics.mean(x[1] for x in rows), statistics.mean(x[2] for x in rows))

def probability(home_rating, away_rating):
    diff = home_rating - away_rating
    p = 1 / (1 + pow(10, -diff / 12))
    return max(0.08, min(0.92, p))

def prediction(game):
    home_hist = history_for(game, "home")
    away_hist = history_for(game, "away")
    if len(home_hist) < 3 or len(away_hist) < 3:
        return None
    h_for, h_against = averages(home_hist)
    a_for, a_against = averages(away_hist)
    home_projected = (h_for * 0.55 + a_against * 0.45) * 1.035
    away_projected = (a_for * 0.55 + h_against * 0.45) * 0.965
    total = home_projected + away_projected
    home_margin = home_projected - away_projected
    p_home = probability(home_margin, 0)
    winner = "Home" if p_home >= 0.5 else "Away"
    confidence = max(p_home, 1 - p_home) * 100
    return {
        "home": team_name(game, "home"),
        "away": team_name(game, "away"),
        "game_id": game.get("id"),
        "league": (game.get("league") or {}).get("name", "Unknown"),
        "date": game_date(game),
        "winner_pick": winner,
        "winner": team_name(game, "home") if winner == "Home" else team_name(game, "away"),
        "home_win_probability": round(p_home * 100, 1),
        "away_win_probability": round((1-p_home) * 100, 1),
        "confidence": round(confidence, 1),
        "projected_home_points": round(home_projected, 1),
        "projected_away_points": round(away_projected, 1),
        "projected_total_points": round(total, 1),
        "projected_margin": round(abs(home_margin), 1),
        "home_last5": len(home_hist),
        "away_last5": len(away_hist),
        "status": "pending"
    }

def settle_history(perf, today_games):
    by_id = {str(g.get("id")): g for g in today_games}
    for item in perf.get("predictions", []):
        if item.get("status") != "pending":
            continue
        g = by_id.get(str(item.get("game_id")))
        if not g or not completed(g):
            continue
        hs, aws = score(g, "home"), score(g, "away")
        if hs is None or aws is None:
            continue
        actual = "Home" if hs > aws else ("Away" if aws > hs else "Tie")
        item["actual_home_points"] = hs
        item["actual_away_points"] = aws
        item["status"] = "won" if actual == item["winner_pick"] else "lost"

def main():
    if not API_KEY:
        raise RuntimeError("Missing APISPORTS_KEY repository secret.")
    now = datetime.now(TZ)
    today = now.date().isoformat()
    games = api("games", {"date": today, "timezone": TZ_NAME})
    games = [g for g in games if (g.get("status") or {}).get("short") == "NS"]
    picks = []
    for g in games:
        try:
            p = prediction(g)
            if p:
                picks.append(p)
        except Exception as exc:
            print(f"Skipping game {g.get('id')}: {exc}")
    picks.sort(key=lambda x: (x["confidence"], x["home_last5"] + x["away_last5"]), reverse=True)
    picks = picks[:10]

    data = {
        "generated_at": now.isoformat(),
        "date": today,
        "fixtures_found": len(games),
        "fixtures_analyzed": len(picks),
        "api_requests_used": request_count,
        "picks": picks,
        "notes": [
            "Up to 10 strongest winner predictions are shown.",
            "Each team needs at least three completed recent games; five are used when available.",
            "Projected points are model estimates, not bookmaker totals or guaranteed outcomes.",
            "Spread and over/under betting picks are not published because no verified market lines are supplied."
        ]
    }
    perf = read_json(PERF_PATH, {"updated_at": None, "summary": {}, "predictions": []})
    settle_history(perf, api("games", {"date": today, "timezone": TZ_NAME}))
    known = {str(x.get("game_id")) for x in perf.get("predictions", [])}
    for p in picks:
        if str(p["game_id"]) not in known:
            perf.setdefault("predictions", []).append({k: p[k] for k in ("game_id","date","league","home","away","winner_pick","winner","confidence","status")})
    rows = perf.get("predictions", [])
    settled = [x for x in rows if x.get("status") in ("won","lost")]
    won = sum(x.get("status") == "won" for x in settled)
    perf["updated_at"] = now.isoformat()
    perf["summary"] = {
        "total": len(rows), "settled": len(settled),
        "pending": sum(x.get("status") == "pending" for x in rows),
        "won": won, "lost": len(settled)-won,
        "hit_rate": round(won/len(settled)*100,1) if settled else None
    }
    write_json(DATA_PATH, data)
    write_json(PERF_PATH, perf)
    print(f"Date: {today}; fixtures: {len(games)}; predictions: {len(picks)}; API requests: {request_count}")

if __name__ == "__main__":
    main()
