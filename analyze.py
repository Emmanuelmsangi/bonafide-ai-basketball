import json
import os
import requests
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

BASE = "https://api.sportstatsapi.com/api/v1/basketball"
KEY = os.getenv("SPORTSTATS_API_KEY", "").strip()
TZ = ZoneInfo(os.getenv("TIMEZONE", "America/Chicago"))
DATA_PATH = "docs/data.json"
PERF_PATH = "docs/performance.json"
MAX_REQUESTS = 1
requests_used = 0
session = requests.Session()
session.headers.update({"Authorization": f"Bearer {KEY}"})

def api_matches(params):
    global requests_used
    if requests_used >= MAX_REQUESTS:
        raise RuntimeError("Safety request limit reached")
    response = session.get(BASE + "/matches", params=params, timeout=30)
    requests_used += 1
    response.raise_for_status()
    body = response.json()
    if body.get("success") is False or body.get("error"):
        raise RuntimeError(str(body.get("error") or body))
    meta = body.get("meta") or {}
    rows = body.get("data") or []
    if not isinstance(rows, list):
        raise RuntimeError("SportStatsAPI returned an unexpected data shape: " + type(rows).__name__)
    sample = rows[0] if rows else {}
    print("API response diagnostics: success=" + str(body.get("success")) +
          "; data_rows=" + str(len(rows)) +
          "; meta_total=" + str(meta.get("total")) +
          "; meta_warnings=" + str(meta.get("warnings")) +
          "; meta_has_more=" + str(meta.get("has_more")) +
          "; sample_keys=" + str(sorted(sample.keys())) +
          "; sample_identity=" + str({k: sample.get(k) for k in ("id","match_id","code","start_at","start_date","status","status_code","league_id","league_code","league_name")}) +
          "; home_team=" + str(sample.get("home_team")) +
          "; away_team=" + str(sample.get("away_team")))
    return rows, meta

def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default

def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

NBA_LEAGUE_CODE = "l1jy"

def team(match, side):
    return match.get(side + "_team") or {}

def match_id(match):
    return match.get("id") or match.get("match_id") or match.get("code")

def league_key(match):
    return str(match.get("league_code") or match.get("league_id") or "")

def team_key(match, side):
    t = team(match, side)
    return str(t.get("id") or t.get("code") or t.get("name") or "")

def score(match, side):
    value = team(match, side).get("score")
    try:
        return float(value)
    except (TypeError, ValueError):
        return None

def is_final(match):
    code = str(match.get("status_code") or "").lower()
    status = str(match.get("status") or "").lower()
    return code in {"finished", "final", "completed", "ft", "aot", "after overtime"} or status in {"finished", "final", "completed", "ft", "after overtime"}

def match_date(match):
    return str(match.get("start_at") or match.get("start_date") or "")

def local_match_day(match):
    raw = match_date(match)
    if not raw:
        return ""
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if value.tzinfo is None:
            value = value.replace(tzinfo=ZoneInfo("UTC"))
        return value.astimezone(TZ).date().isoformat()
    except ValueError:
        return raw[:10]

def fetch_range(start, end):
    # Free plan allows only five requests per minute. One broad request per run
    # avoids pagination bursts; results accumulate in docs/history.json over days.
    rows, _ = api_matches({
        "league_id": NBA_LEAGUE_CODE,
        "date_from": start,
        "date_to": end,
        "limit": 100,
        "offset": 0,
        "order": "desc"
    })
    return rows

def main():
    if not KEY:
        raise RuntimeError("Missing SPORTSTATS_API_KEY GitHub secret.")
    now = datetime.now(TZ)
    today = now.date()
    today_s = today.isoformat()
    start_s = (today - timedelta(days=35)).isoformat()
    # NBA evening tipoffs in the US are often on the next UTC calendar day.
    # Include the next three local days so upcoming games are not excluded.
    end_s = (today + timedelta(days=3)).isoformat()

    # Start with NBA only. The provider identifies the NBA as league code l1jy.
    # The extra UTC calendar day captures evening games in US local time.
    recent = fetch_range(start_s, end_s)
    print("Returned league codes: " + str(sorted({str(m.get("league_code")) for m in recent})))
    recent = [m for m in recent
              if league_key(m) == NBA_LEAGUE_CODE
              or "nba" in str(m.get("league_name", "")).lower()]
    # Keep a rolling local history so each daily run needs only one API request.
    history_path = "docs/history.json"
    saved_history = read_json(history_path, [])
    # Earlier versions stored history as {"days": {...}}; accept both layouts.
    if isinstance(saved_history, dict):
        day_map = saved_history.get("days", {})
        if isinstance(day_map, dict):
            saved_history = [m for day_rows in day_map.values()
                             if isinstance(day_rows, list)
                             for m in day_rows if isinstance(m, dict)]
        else:
            saved_history = []
    if not isinstance(saved_history, list):
        saved_history = []
    merged = {str(match_id(m)): m for m in saved_history
              if isinstance(m, dict) and match_id(m) is not None
              and (league_key(m) == NBA_LEAGUE_CODE or "nba" in str(m.get("league_name", "")).lower())}
    for m in recent:
        mid = match_id(m)
        if mid is not None:
            merged[str(mid)] = m
    recent = list(merged.values())
    recent.sort(key=lambda m: match_date(m), reverse=True)
    write_json(history_path, recent)

    horizon_end = (today + timedelta(days=3)).isoformat()
    # Build picks for the next three local calendar days, not only today.
    # This avoids an empty dashboard on NBA off-days.
    candidate_rows = [m for m in recent
                      if today_s <= local_match_day(m) <= horizon_end]

    forms = {}
    for m in recent:
        if not is_final(m):
            continue
        hp, ap = score(m, "home"), score(m, "away")
        if hp is None or ap is None:
            continue
        lid = league_key(m)
        for side, scored, conceded in (("home", hp, ap), ("away", ap, hp)):
            tid = team_key(m, side)
            if not tid:
                continue
            forms.setdefault((lid, tid), []).append({
                "date": match_date(m), "for": scored, "against": conceded
            })
    for values in forms.values():
        values.sort(key=lambda x: x["date"], reverse=True)

    print(f"Form-building diagnostics: final matches={sum(1 for m in recent if is_final(m))}; teams with form={len(forms)}; upcoming fixtures={len(candidate_rows)}")
    picks = []
    for m in candidate_rows:
        if is_final(m) or str(m.get("status_code", "")).lower() not in {"scheduled", "not_started", "ns", "upcoming"}:
            continue
        lid = league_key(m)
        h, a = team(m, "home"), team(m, "away")
        hf = forms.get((lid, team_key(m, "home")), [])[:5]
        af = forms.get((lid, team_key(m, "away")), [])[:5]
        if len(hf) < 3 or len(af) < 3:
            continue
        h_for = sum(x["for"] for x in hf) / len(hf)
        h_against = sum(x["against"] for x in hf) / len(hf)
        a_for = sum(x["for"] for x in af) / len(af)
        a_against = sum(x["against"] for x in af) / len(af)
        hp = (0.55 * h_for + 0.45 * a_against) * 1.035
        ap = (0.55 * a_for + 0.45 * h_against) * 0.965
        diff = hp - ap
        p_home = max(0.08, min(0.92, 1 / (1 + 10 ** (-diff / 12))))
        side = "home" if p_home >= 0.5 else "away"
        picks.append({
            "game_id": match_id(m),
            "date": match_date(m),
            "league": m.get("league_name") or "Basketball",
            "home": h.get("display_name") or h.get("name") or "Home",
            "away": a.get("display_name") or a.get("name") or "Away",
            "winner_pick": "Home" if side == "home" else "Away",
            "winner": (h if side == "home" else a).get("display_name") or (h if side == "home" else a).get("name"),
            "home_win_probability": round(p_home * 100, 1),
            "away_win_probability": round((1-p_home) * 100, 1),
            "confidence": round(max(p_home, 1-p_home) * 100, 1),
            "projected_home_points": round(hp, 1),
            "projected_away_points": round(ap, 1),
            "projected_total_points": round(hp+ap, 1),
            "home_last5": len(hf),
            "away_last5": len(af),
            "status": "pending"
        })
    picks.sort(key=lambda x: x["confidence"], reverse=True)
    picks = picks[:10]

    performance = read_json(PERF_PATH, {"summary": {}, "predictions": []})
    final_by_id = {str(match_id(m)): m for m in recent if is_final(m)}
    for row in performance.get("predictions", []):
        if row.get("status") != "pending":
            continue
        m = final_by_id.get(str(row.get("game_id")))
        if not m:
            continue
        hp, ap = score(m, "home"), score(m, "away")
        if hp is None or ap is None or hp == ap:
            continue
        actual = "Home" if hp > ap else "Away"
        row["status"] = "won" if row.get("winner_pick") == actual else "lost"
        row["actual_home_points"], row["actual_away_points"] = hp, ap
    known = {str(x.get("game_id")) for x in performance.get("predictions", [])}
    for p in picks:
        if str(p["game_id"]) not in known:
            performance.setdefault("predictions", []).append({
                k: p[k] for k in ("game_id","date","league","home","away","winner_pick","winner","confidence","status")
            })
    rows = performance.get("predictions", [])
    settled = [x for x in rows if x.get("status") in ("won","lost")]
    wins = sum(x.get("status") == "won" for x in settled)
    performance["updated_at"] = now.isoformat()
    performance["summary"] = {
        "total": len(rows), "settled": len(settled),
        "pending": sum(x.get("status") == "pending" for x in rows),
        "won": wins, "lost": len(settled)-wins,
        "hit_rate": round(wins/len(settled)*100,1) if settled else None
    }
    write_json(PERF_PATH, performance)
    write_json(DATA_PATH, {
        "generated_at": now.isoformat(), "date": today_s, "forecast_window_days": 3,
        "fixtures_found": len(candidate_rows), "fixtures_analyzed": len(picks), "teams_with_form": len(forms),
        "api_requests_used": requests_used, "recent_matches_loaded": len(recent),
        "picks": picks,
        "notes": [
            "NBA only (SportStatsAPI league code l1jy).",
            "Up to five recent completed NBA games per team; at least three required.",
            "Up to ten strongest winner predictions. Estimates are not guarantees.",
            "Data: SportStatsAPI (https://sportstatsapi.com).",
            "No verified bookmaker lines are supplied, so no spread or totals betting picks are shown."
        ]
    })
    print(f"SportStatsAPI NBA OK; recent matches {len(recent)}; upcoming fixtures {len(candidate_rows)}; "
          f"qualified picks {len(picks)}; requests {requests_used}")

if __name__ == "__main__":
    main()
