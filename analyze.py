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
MAX_REQUESTS = 5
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

def period_score(match, quarter, side):
    # Provider supplies either quarter_scores.q1..q4 or a periods list.
    qs = match.get("quarter_scores") or {}
    item = qs.get("q" + str(quarter)) if isinstance(qs, dict) else None
    if isinstance(item, dict):
        value = item.get(side)
        try:
            return float(value)
        except (TypeError, ValueError):
            pass
    periods = match.get("periods") or []
    if isinstance(periods, list):
        for period in periods:
            if str(period.get("period") or "") == str(quarter):
                try:
                    return float(period.get(side))
                except (TypeError, ValueError):
                    return None
    return None

def spread_buffer(values, minimum):
    # A modest safety margin based on recent scoring volatility.
    clean = [float(v) for v in values if v is not None]
    if len(clean) >= 3:
        mean = sum(clean) / len(clean)
        variance = sum((v - mean) ** 2 for v in clean) / len(clean)
        sd = variance ** 0.5
    else:
        sd = minimum / 0.35
    return round(max(minimum, 0.35 * sd), 1)

def total_market(projection, values, minimum):
    buffer = spread_buffer(values, minimum)
    return {
        "projection": round(projection, 1),
        "over_if_line_at_or_below": round(projection - buffer, 1),
        "under_if_line_at_or_above": round(projection + buffer, 1),
        "no_bet_between": [
            round(projection - buffer, 1),
            round(projection + buffer, 1)
        ],
        "buffer": buffer,
        "sample": len(values)
    }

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

def normalized_team_name(value):
    return "".join(ch.lower() for ch in str(value or "") if ch.isalnum())

def performance_match_day(value):
    if not value:
        return ""
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=ZoneInfo("UTC"))
        return parsed.astimezone(TZ).date().isoformat()
    except ValueError:
        return str(value)[:10]

def performance_team_name(match, side):
    value = team(match, side)
    return value.get("display_name") or value.get("name") or ""

def fetch_range(start, end):
    # Fetch up to five pages (500 matches) across all competitions.
    # This uses the provider's full five-requests-per-minute allowance.
    # History accumulates between daily runs.
    all_rows = []
    for page in range(MAX_REQUESTS):
        rows, meta = api_matches({
            "date_from": start,
            "date_to": end,
            "limit": 100,
            "offset": page * 100,
            "order": "desc"
        })
        all_rows.extend(rows)
        # Some provider responses omit has_more even when the result is paginated.
        # Continue by offset while a full page is returned; stop only on an
        # explicit has_more=false or a short/empty page.
        if meta.get("has_more") is False or len(rows) < 100:
            break
    return all_rows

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

    # Analyze all basketball competitions returned by the provider.
    # The extra UTC calendar day captures evening games in US local time.
    recent = fetch_range(start_s, end_s)
    print("Returned league codes: " + str(sorted({str(m.get("league_code")) for m in recent})))
    print("Returned leagues: " + str(sorted({str(m.get("league_name")) for m in recent})))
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
              if isinstance(m, dict) and match_id(m) is not None}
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
            q_for, q_against = {}, {}
            for q in range(1, 5):
                own_q = period_score(m, q, side)
                opp_q = period_score(m, q, "away" if side == "home" else "home")
                if own_q is not None and opp_q is not None:
                    q_for[str(q)] = own_q
                    q_against[str(q)] = opp_q
            forms.setdefault((lid, tid), []).append({
                "date": match_date(m), "for": scored, "against": conceded,
                "quarters_for": q_for, "quarters_against": q_against
            })
    for values in forms.values():
        values.sort(key=lambda x: x["date"], reverse=True)

    # Build transparent per-league coverage diagnostics. This shows which
    # competitions have enough same-league history to qualify for predictions.
    league_stats = {}
    league_names_by_key = {}
    for m in recent:
        lname = str(m.get("league_name") or "Unknown competition")
        lid = league_key(m)
        if lid:
            league_names_by_key[lid] = lname
        stat = league_stats.setdefault(lname, {
            "league": lname, "matches_loaded": 0, "completed_matches": 0,
            "upcoming_fixtures": 0, "teams_with_form": 0,
            "eligible_fixtures": 0, "selected_picks": 0
        })
        stat["matches_loaded"] += 1
        if is_final(m) and score(m, "home") is not None and score(m, "away") is not None:
            stat["completed_matches"] += 1
    for m in candidate_rows:
        lname = str(m.get("league_name") or "Unknown competition")
        if not is_final(m) and str(m.get("status_code", "")).lower() in {"scheduled", "not_started", "ns", "upcoming"}:
            league_stats.setdefault(lname, {
                "league": lname, "matches_loaded": 0, "completed_matches": 0,
                "upcoming_fixtures": 0, "teams_with_form": 0,
                "eligible_fixtures": 0, "selected_picks": 0
            })["upcoming_fixtures"] += 1
    for (lid, tid), values in forms.items():
        lname = league_names_by_key.get(lid, "Unknown competition")
        league_stats.setdefault(lname, {
            "league": lname, "matches_loaded": 0, "completed_matches": 0,
            "upcoming_fixtures": 0, "teams_with_form": 0,
            "eligible_fixtures": 0, "selected_picks": 0
        })["teams_with_form"] += 1
    for m in candidate_rows:
        if is_final(m) or str(m.get("status_code", "")).lower() not in {"scheduled", "not_started", "ns", "upcoming"}:
            continue
        lid = league_key(m)
        if len(forms.get((lid, team_key(m, "home")), [])) >= 3 and len(forms.get((lid, team_key(m, "away")), [])) >= 3:
            lname = str(m.get("league_name") or "Unknown competition")
            league_stats.setdefault(lname, {
                "league": lname, "matches_loaded": 0, "completed_matches": 0,
                "upcoming_fixtures": 0, "teams_with_form": 0,
                "eligible_fixtures": 0, "selected_picks": 0
            })["eligible_fixtures"] += 1
    print(f"Form-building diagnostics: final matches={sum(1 for m in recent if is_final(m))}; teams with form={len(forms)}; upcoming fixtures={len(candidate_rows)}")
    picks = []
    for m in candidate_rows:
        if is_final(m) or str(m.get("status_code", "")).lower() not in {"scheduled", "not_started", "ns", "upcoming"}:
            continue
        lid = league_key(m)
        h, a = team(m, "home"), team(m, "away")
        hf = forms.get((lid, team_key(m, "home")), [])[:7]
        af = forms.get((lid, team_key(m, "away")), [])[:7]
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
        quarter_outlook = {}
        quarter_candidates = []
        for q in range(1, 5):
            hq = [x for x in hf if str(q) in x.get("quarters_for", {}) and str(q) in x.get("quarters_against", {})]
            aq = [x for x in af if str(q) in x.get("quarters_for", {}) and str(q) in x.get("quarters_against", {})]
            if len(hq) < 3 or len(aq) < 3:
                continue
            hq_for = sum(x["quarters_for"][str(q)] for x in hq) / len(hq)
            hq_against = sum(x["quarters_against"][str(q)] for x in hq) / len(hq)
            aq_for = sum(x["quarters_for"][str(q)] for x in aq) / len(aq)
            aq_against = sum(x["quarters_against"][str(q)] for x in aq) / len(aq)
            qhp = 0.55 * hq_for + 0.45 * aq_against
            qap = 0.55 * aq_for + 0.45 * hq_against
            qdiff = qhp - qap
            qhome = max(0.08, min(0.92, 1 / (1 + 10 ** (-qdiff / 4.5))))
            qpick = "Home" if qhome >= 0.5 else "Away"
            qconfidence = round(max(qhome, 1-qhome) * 100, 1)
            quarter_outlook["Q" + str(q)] = {
                "pick": qpick, "home_probability": round(qhome*100,1),
                "away_probability": round((1-qhome)*100,1),
                "confidence": qconfidence,
                "projected_home_points": round(qhp,1),
                "projected_away_points": round(qap,1),
                "home_sample": len(hq), "away_sample": len(aq)
            }
            quarter_candidates.append(("Q" + str(q), qpick, qconfidence))
        best_quarter = max(quarter_candidates, key=lambda x: x[2]) if quarter_candidates else None
        game_total_history = [x["for"] + x["against"] for x in hf + af]
        home_scoring_history = [x["for"] for x in hf]
        away_scoring_history = [x["for"] for x in af]
        game_total_market = total_market(hp + ap, game_total_history, 5.0)
        home_total_market = total_market(hp, home_scoring_history, 3.0)
        away_total_market = total_market(ap, away_scoring_history, 3.0)
        best_market = {"type": "Match winner", "pick": side.title(), "confidence": round(max(p_home,1-p_home)*100,1)}
        if best_quarter and best_quarter[2] > best_market["confidence"]:
            best_market = {"type": best_quarter[0] + " winner", "pick": best_quarter[1], "confidence": best_quarter[2]}
        if best_market["confidence"] < 60:
            best_market["label"] = "NO STRONG PICK"
        elif best_market["confidence"] >= 75:
            best_market["label"] = "STRONG MODEL LEAN"
        else:
            best_market["label"] = "MODEL LEAN"
        picks.append({
            "game_id": match_id(m),
            "date": match_date(m),
            "local_date": local_match_day(m),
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
            "over_under": {
                "game_total": game_total_market,
                "home_team_total": home_total_market,
                "away_team_total": away_total_market
            },
            "projected_total_note": "Enter the sportsbook line to get an Over, Under, or Pass suggestion. The model does not invent bookmaker lines.",
            "best_market": best_market,
            "quarter_outlook": quarter_outlook,
            "home_last7": len(hf),
            "away_last7": len(af),
            "status": "pending"
        })
    # Prioritize games scheduled for the user's local today, then rank by confidence.
    # Keep the dashboard focused on the five strongest eligible games.
    picks.sort(key=lambda x: (x.get("local_date") != today_s, -x["confidence"]))
    picks = picks[:5]
    for p in picks:
        stat = league_stats.setdefault(p.get("league") or "Unknown competition", {
            "league": p.get("league") or "Unknown competition", "matches_loaded": 0,
            "completed_matches": 0, "upcoming_fixtures": 0,
            "teams_with_form": 0, "eligible_fixtures": 0, "selected_picks": 0
        })
        stat["selected_picks"] += 1
    league_coverage = sorted(
        league_stats.values(),
        key=lambda x: (x["eligible_fixtures"], x["upcoming_fixtures"], x["completed_matches"]),
        reverse=True
    )


    performance = read_json(PERF_PATH, {"summary": {}, "predictions": []})
    final_by_id = {str(match_id(m)): m for m in recent if is_final(m)}
    # Some provider records use a different identifier between schedule and final
    # result feeds. Match safely by local date and both team names as a fallback.
    final_by_teams = {}
    for finished in recent:
        if not is_final(finished):
            continue
        key = (local_match_day(finished),
               normalized_team_name(performance_team_name(finished, "home")),
               normalized_team_name(performance_team_name(finished, "away")))
        final_by_teams.setdefault(key, finished)
    for row in performance.get("predictions", []):
        if row.get("status") != "pending":
            continue
        m = final_by_id.get(str(row.get("game_id")))
        reversed_teams = False
        if not m:
            day = performance_match_day(row.get("date"))
            home_name = normalized_team_name(row.get("home"))
            away_name = normalized_team_name(row.get("away"))
            m = final_by_teams.get((day, home_name, away_name))
            if not m:
                m = final_by_teams.get((day, away_name, home_name))
                reversed_teams = m is not None
        if not m:
            continue
        hp, ap = score(m, "home"), score(m, "away")
        if hp is None or ap is None or hp == ap:
            continue
        if reversed_teams:
            hp, ap = ap, hp
        actual = "Home" if hp > ap else "Away"
        row["status"] = "won" if row.get("winner_pick") == actual else "lost"
        row["actual_home_points"], row["actual_away_points"] = hp, ap
        row["actual_total_points"] = hp + ap
        row["result_date"] = match_date(m)
    known = {str(x.get("game_id")) for x in performance.get("predictions", [])}
    for p in picks:
        if str(p["game_id"]) not in known:
            performance.setdefault("predictions", []).append({
                **{k: p[k] for k in ("game_id","date","league","home","away","winner_pick","winner","confidence","status")},
                "predicted_home_points": p["projected_home_points"],
                "predicted_away_points": p["projected_away_points"],
                "predicted_total_points": p["projected_total_points"]
            })
    rows = performance.get("predictions", [])
    settled = [x for x in rows if x.get("status") in ("won","lost")]
    wins = sum(x.get("status") == "won" for x in settled)
    point_errors = []
    total_errors = []
    for row in settled:
        if row.get("actual_home_points") is None or row.get("actual_away_points") is None:
            continue
        if row.get("predicted_home_points") is None or row.get("predicted_away_points") is None:
            continue
        point_errors.extend([
            abs(float(row["actual_home_points"]) - float(row["predicted_home_points"])),
            abs(float(row["actual_away_points"]) - float(row["predicted_away_points"]))
        ])
        predicted_total = row.get("predicted_total_points")
        if predicted_total is not None:
            actual_total = float(row["actual_home_points"]) + float(row["actual_away_points"])
            total_errors.append(abs(actual_total - float(predicted_total)))
    performance["updated_at"] = now.isoformat()
    performance["summary"] = {
        "total": len(rows), "settled": len(settled),
        "pending": sum(x.get("status") == "pending" for x in rows),
        "won": wins, "lost": len(settled)-wins,
        "hit_rate": round(wins/len(settled)*100,1) if settled else None,
        "team_points_mae": round(sum(point_errors)/len(point_errors), 1) if point_errors else None,
        "total_points_mae": round(sum(total_errors)/len(total_errors), 1) if total_errors else None,
        "points_games_measured": len(total_errors)
    }
    # League-by-league prediction results, kept separate from the global score.
    league_performance = {}
    for row in performance.get("predictions", []):
        lname = str(row.get("league") or "Unknown competition")
        stat = league_performance.setdefault(lname, {"league": lname, "total": 0, "settled": 0, "pending": 0, "won": 0, "lost": 0})
        stat["total"] += 1
        if row.get("status") == "pending":
            stat["pending"] += 1
        elif row.get("status") in ("won", "lost"):
            stat["settled"] += 1
            stat[row["status"]] += 1
    for stat in league_performance.values():
        stat["hit_rate"] = round(stat["won"] / stat["settled"] * 100, 1) if stat["settled"] else None
    write_json(PERF_PATH, performance)
    recent_results = []
    completed_matches = [m for m in recent if is_final(m)
                         and score(m, "home") is not None and score(m, "away") is not None]
    completed_matches.sort(key=lambda m: match_date(m), reverse=True)
    for finished in completed_matches[:40]:
        recent_results.append({
            "game_id": match_id(finished),
            "date": match_date(finished),
            "local_date": local_match_day(finished),
            "league": finished.get("league_name") or "Basketball",
            "home": performance_team_name(finished, "home"),
            "away": performance_team_name(finished, "away"),
            "home_points": score(finished, "home"),
            "away_points": score(finished, "away"),
            "total_points": score(finished, "home") + score(finished, "away")
        })
    prediction_history = sorted(performance.get("predictions", []),
                                key=lambda x: str(x.get("date") or ""), reverse=True)[:40]
    write_json(DATA_PATH, {
        "generated_at": now.isoformat(), "date": today_s, "forecast_window_days": 3,
        "fixtures_found": len(candidate_rows), "fixtures_analyzed": len(picks), "teams_with_form": len(forms),
        "api_requests_used": requests_used, "recent_matches_loaded": len(recent),
        "picks": picks,
        "league_coverage": league_coverage,
        "league_performance": sorted(league_performance.values(), key=lambda x: (x["settled"], x["total"]), reverse=True),
        "recent_results": recent_results,
        "prediction_history": prediction_history,
        "notes": [
            "All basketball leagues and competitions returned by SportStatsAPI; league_coverage reports which leagues have enough recent same-league form to qualify.",
            "Up to seven recent completed games per team within the same league; at least three required.",
            "Fetches up to 500 matches per run across all competitions using offset pagination; daily history accumulates, subject to provider coverage and free-plan limits.",
            "Point forecast accuracy is tracked with mean absolute error (MAE); lower is better.",
            "Top five eligible predictions, prioritizing today's local games and then winner confidence. Estimates are not guarantees.",
            "Data: SportStatsAPI (https://sportstatsapi.com).",
            "Projected team points and game total are model estimates, not sportsbook lines.",
            "Quarter winner estimates use available Q1-Q4 scores from at least three recent games per team; quarters without enough data are omitted.",
            "Over/Under guidance is available for game total and each team's total: enter the actual sportsbook line; the model recommends Over or Under only when the line clears a volatility-based safety margin, otherwise Pass.",
            "No bookmaker lines are supplied by the data provider; users enter their sportsbook lines for comparison."
        ]
    })
    print(f"SportStatsAPI all-leagues OK; recent matches {len(recent)}; upcoming fixtures {len(candidate_rows)}; "
          f"qualified picks {len(picks)}; requests {requests_used}")

if __name__ == "__main__":
    main()
