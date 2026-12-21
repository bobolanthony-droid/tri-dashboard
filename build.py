"""Build site/index.html from ./data: derive metrics, encrypt them, inline into template.html.

All athlete-specific rules live in the constants below.
"""
import base64
import json
import math
import os
import re
import statistics
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
OUT = ROOT / "site" / "index.html"

# --- Athlete rules -----------------------------------------------------------
RACE_DATE = date(2027, 4, 15)           # "mid-April 2027"
GOAL_SECS = 3 * 3600
LAST_SPRINT = "1:28"
FTP_FROM = "2026-10-05"                 # FTP values before this date are ignored
FTP_BASELINE = 176                      # Zwift ramp test on FTP_FROM; later values come from intervals.icu
FTP_TEST_WORDS = ("ramp test", "ftp test")
COMBINED_RACE_DATE = "2026-09-13"       # sprint tri logged as one 26.7 km "run"
LONG_RUN_M = 6000                       # runs at/above this count as "longer"
SWIM_REST_FACTOR = 1.35                 # a length slower than 1.35x median includes rest
PBKDF2_ITER = 310_000
Z2_WARMUP_S = 300                       # ignore the first 5 min (HR still rising)
Z2_MIN_S = 300                          # a session needs 5+ min in the Z2 band to count
# Fitness target path. To aim higher or lower, edit TARGET_PEAK_CTL only: the ramp and the weekly
# loads are worked out from it (about 4-5 h/week supports 28-30).
TARGET_PEAK_CTL = 29                    # fitness when the taper starts
TARGET_FROM = "2026-12-21"              # first week of the path; it starts from the CTL of the day before
TARGET_MAX_RAMP = 1.5                   # never ask for more than this CTL gain in a week
TARGET_RECOVERY_EVERY = 4               # every 4th week is a recovery week...
TARGET_RECOVERY_DIP = 0.5               # ...where CTL drops by this much
TARGET_TAPER_DAYS = 10                  # days between the peak and race day
TARGET_TAPER_LOAD = 0.5                 # daily load in the taper, as a share of the last build week's

SPORTS = {
    "Swim": "Swim", "OpenWaterSwim": "Swim",
    "Ride": "Bike", "VirtualRide": "Bike", "MountainBikeRide": "Bike", "GravelRide": "Bike",
    "TrackRide": "Bike", "Cyclocross": "Bike",
    "Run": "Run", "VirtualRun": "Run", "TrailRun": "Run",
    "Padel": "Padel",
}
EXCLUDED_TYPES = {"WeightTraining"}     # strength is not logged


def load(name, default):
    p = DATA / name
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def env(name):
    envf = ROOT / ".env"
    if envf.exists():
        for line in envf.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return os.environ.get(name, "").strip()


def github_repo():
    """owner/name for the sync button: set by Actions, else read from the git remote."""
    if os.environ.get("GITHUB_REPOSITORY"):
        return os.environ["GITHUB_REPOSITORY"]
    try:
        url = subprocess.run(["git", "remote", "get-url", "origin"], cwd=ROOT, capture_output=True, text=True).stdout
    except OSError:
        return ""
    m = re.search(r"github\.com[:/]([^/]+/[^/.\s]+)", url)
    return m.group(1) if m else ""


def is_combined_race(a):
    return (a["start_date_local"][:10] == COMBINED_RACE_DATE and a.get("type") == "Run"
            and (a.get("distance") or 0) > 20000)


def swim_lengths(iv):
    return [x for x in (iv or {}).get("icu_intervals") or []
            if (x.get("distance") or 0) > 0 and (x.get("moving_time") or 0) > 0]


def swim_set_pace(a, iv):
    """Pace per 100 m from swimming lengths only; lengths that contain wall rest are dropped."""
    dist, mov = a.get("distance") or 0, a.get("moving_time") or 0
    avg_incl_rest = (a.get("elapsed_time") or mov) / dist * 100 if dist else None
    if a["type"] == "OpenWaterSwim":
        return {"set": mov / dist * 100 if dist else None, "avg": avg_incl_rest, "kept": None, "dropped": 0, "ow": True}
    lens = swim_lengths(iv)
    if not lens:
        return {"set": None, "avg": avg_incl_rest, "kept": 0, "dropped": 0, "ow": False}
    med = statistics.median(x["moving_time"] for x in lens)
    kept = [x for x in lens if x["moving_time"] <= SWIM_REST_FACTOR * med]
    d = sum(x["distance"] for x in kept)
    t = sum(x["moving_time"] for x in kept)
    return {"set": t / d * 100 if d else None, "avg": avg_incl_rest, "kept": len(kept),
            "dropped": len(lens) - len(kept), "ow": False}


def css_from_test(a, iv, pool):
    """Find the 400 and 200 as continuous blocks of rest-free lengths; CSS = (T400 - T200) / 2."""
    lens = swim_lengths(iv)
    if len(lens) < 16 or not pool:
        return None
    med = statistics.median(x["moving_time"] for x in lens)
    blocks, cur = [], []
    for x in lens:
        if x["moving_time"] <= SWIM_REST_FACTOR * med:
            cur.append(x["moving_time"])
        elif cur:
            blocks.append(cur); cur = []
    if cur:
        blocks.append(cur)
    n400, n200 = 400 / pool, 200 / pool
    i400 = max(range(len(blocks)), key=lambda i: len(blocks[i]))
    b400 = blocks[i400]
    after = [b for b in blocks[i400 + 1:] if n200 * 0.6 <= len(b) <= n200 * 1.4]
    if len(b400) < n400 * 0.75 or not after:
        return None
    b200 = max(after, key=len)
    t400 = statistics.mean(b400) * n400
    t200 = statistics.mean(b200) * n200
    if t400 <= t200:
        return None
    return {"date": a["start_date_local"][:10], "id": a["id"], "t400": round(t400), "t200": round(t200),
            "css": (t400 - t200) / 2, "n400": len(b400), "n200": len(b200)}


def power_label(cid, label):
    """'r.<from>.<to>' ranges are the windows before / since the latest FTP test."""
    if not cid or not cid.startswith("r."):
        return label
    _, lo, hi = cid.split(".")
    fmt = lambda d: f"{int(d[8:])} {date.fromisoformat(d).strftime('%b')}"
    return f"Since {fmt(lo)} FTP test" if hi >= date.today().isoformat() else f"Before ({fmt(lo)} – {fmt(hi)})"


def css_history(acts_raw, swim_setting, attempts, tests, today):
    """CSS over time: tests estimated from the watch's lengths, plus changes to the intervals.icu swim
    threshold pace. A test swim still carries the old threshold, so a change is dated to the latest
    CSS test since the previous change (else the day it first appears). A test with no watch result
    and no threshold change after it confirmed the threshold, so that value is its result. On the
    same day, the intervals.icu value wins over the watch estimate."""
    hist = [{"d": t["date"], "css": t["css"], "src": "watch", "t400": t["t400"], "t200": t["t200"]} for t in tests]
    swims = sorted((a for a in acts_raw if SPORTS.get(a.get("type")) == "Swim" and a.get("threshold_pace")),
                   key=lambda a: a["start_date_local"])
    seen = [(a["start_date_local"][:10], 100 / a["threshold_pace"]) for a in swims]
    if swim_setting:
        seen.append((today, 100 / swim_setting))
    prev, last = None, ""
    for d, v in seen:
        if prev is not None and abs(v - prev) >= 0.5:
            t = [x for x in attempts if last < x <= d]
            last = t[-1] if t else d
            hist.append({"d": last, "css": v, "src": "intervals.icu"})
        prev = v
    for d in attempts:
        if not any(h["d"] == d for h in hist):
            # threshold in effect after the test: the next swim's recorded value, else today's setting
            after = next((v for sd, v in seen if sd > d), seen[-1][1] if seen else None)
            if after:
                hist.append({"d": d, "css": after, "src": "unchanged"})
    rank = {"watch": 0, "unchanged": 1, "intervals.icu": 2}
    return sorted(hist, key=lambda h: (h["d"], rank[h["src"]]))


def css_at(hist, d, fallback):
    """CSS in effect on day d: the latest entry on or before it, else the threshold-pace fallback."""
    return next((h["css"] for h in reversed(hist) if h["d"] <= d), fallback)


def bike_speed(watts, mass, cda=0.32, crr=0.005, rho=1.2, eta=0.97):
    lo, hi = 1.0, 20.0
    for _ in range(60):
        v = (lo + hi) / 2
        p = (0.5 * rho * cda * v ** 3 + crr * mass * 9.81 * v) / eta
        lo, hi = (v, hi) if p < watts else (lo, v)
    return v


def riegel(t, d_from, d_to, k=1.06):
    return t * (d_to / d_from) ** k


def z2_benchmark(a, sport):
    """Average run pace or bike power over the seconds spent in the athlete's Z2 HR band."""
    st = load(f"streams/{a['id']}.json", None)
    zones = a.get("icu_hr_zones") or []
    if not st or len(zones) < 2:
        return None
    lo, hi = zones[0], zones[1]   # Z2 = above the top of Z1, up to the top of Z2
    hr, v, w = st.get("heartrate") or [], st.get("velocity_smooth") or [], st.get("watts") or []
    src, floor = (v, 1.8) if sport == "Run" else (w, 30)   # ignore walking / soft-pedalling
    vals = [src[i] for i in range(Z2_WARMUP_S, min(len(hr), len(src)))
            if hr[i] and lo < hr[i] <= hi and src[i] and src[i] > floor]
    if len(vals) < Z2_MIN_S:
        return None
    m = sum(vals) / len(vals)
    return {"lo": lo + 1, "hi": hi, "secs": len(vals), **({"pace": 1000 / m} if sport == "Run" else {"w": round(m)})}


def target_path(wellness, load_per_hour):
    """Daily target CTL and the weekly load that produces it, using intervals.icu's own formula
    (CTL moves toward the day's load by 1 - e^(-1/42)). Mon-Sun weeks: build weeks share one ramp,
    sized to hit TARGET_PEAK_CTL when the taper starts and capped at TARGET_MAX_RAMP; every
    TARGET_RECOVERY_EVERY-th week dips; then the taper runs to race morning."""
    before = [w for w in wellness if w["id"] < TARGET_FROM and w.get("ctl") is not None]
    if not before:
        return None
    start, atl = before[-1]["ctl"], before[-1].get("atl") or before[-1]["ctl"]
    first = date.fromisoformat(TARGET_FROM)
    first -= timedelta(days=first.weekday())
    taper_from = RACE_DATE - timedelta(days=TARGET_TAPER_DAYS)

    # Blocks of [first day, days, kind]; the last one is short if the taper starts mid-week
    blocks, d = [], first
    while d < taper_from:
        blocks.append([d, min(7, (taper_from - d).days), "build"])
        d += timedelta(days=7)
    for i in range(TARGET_RECOVERY_EVERY - 1, len(blocks) - 1, TARGET_RECOVERY_EVERY):
        blocks[i][2] = "recovery"   # never the last block: the taper follows it
    n_rec = sum(k == "recovery" for _, _, k in blocks)
    build_weeks = sum(n / 7 for _, n, k in blocks if k == "build")
    needed = (TARGET_PEAK_CTL - start + TARGET_RECOVERY_DIP * n_rec) / build_weeks if build_weeks else 0
    ramp = max(0, min(needed, TARGET_MAX_RAMP))

    ctl, path = start, [[(first - timedelta(days=1)).isoformat(), round(start, 1)]]
    weeks = {}

    def add_days(d0, n, load, kind):
        nonlocal ctl, atl
        for i in range(n):
            d = d0 + timedelta(days=i)
            ctl += (load - ctl) * (1 - math.exp(-1 / 42))
            atl += (load - atl) * (1 - math.exp(-1 / 7))
            path.append([d.isoformat(), round(ctl, 1)])
            w = weeks.setdefault((d - timedelta(days=d.weekday())).isoformat(), {"load": 0, "kind": kind})
            w["load"] += load
            w["ctl"] = round(ctl, 1)

    build_load = 0
    for d0, n, kind in blocks:
        change = ramp * n / 7 if kind == "build" else -TARGET_RECOVERY_DIP
        load = max(0, ctl + change / (1 - math.exp(-n / 42)))   # constant daily load giving that change
        build_load = load if kind == "build" else build_load
        add_days(d0, n, load, kind)
    peak = ctl
    add_days(taper_from, TARGET_TAPER_DAYS, build_load * TARGET_TAPER_LOAD, "taper")
    path.append([RACE_DATE.isoformat(), round(ctl, 1)])

    return {"from": first.isoformat(), "start": round(start, 1), "goal": TARGET_PEAK_CTL, "peak": round(peak, 1),
            "peakDay": (taper_from - timedelta(days=1)).isoformat(), "ramp": round(ramp, 1), "maxRamp": TARGET_MAX_RAMP,
            "capped": needed > TARGET_MAX_RAMP, "dip": TARGET_RECOVERY_DIP, "every": TARGET_RECOVERY_EVERY,
            "taperDays": TARGET_TAPER_DAYS, "raceDay": RACE_DATE.isoformat(), "race": round(ctl, 1), "raceForm": round(ctl - atl),
            "loadPerHour": round(load_per_hour) if load_per_hour else None, "path": path,
            "weeks": [{"w": k, "load": 5 * round(v["load"] / 5), "kind": v["kind"], "ctl": v["ctl"],
                       "h": round(v["load"] / load_per_hour, 1) if load_per_hour else None} for k, v in sorted(weeks.items())]}


def ftp_history(acts_raw, athlete, today):
    """FTP over time: the baseline, then intervals.icu's FTP as recorded on each later ride plus the
    current Ride setting. A test ride still carries the old FTP, so a new value is dated to the latest
    ramp/FTP test since the previous change, or else to the day it first appears."""
    hist = [{"d": FTP_FROM, "w": FTP_BASELINE, "src": "Zwift ramp test"}]
    rides = sorted((a for a in acts_raw if SPORTS.get(a.get("type")) == "Bike" and a["start_date_local"][:10] > FTP_FROM),
                   key=lambda a: a["start_date_local"])
    seen = [(a["start_date_local"][:10], a["icu_ftp"]) for a in rides if a.get("icu_ftp")]
    setting = next((x.get("ftp") for x in athlete.get("sportSettings", []) if "Ride" in (x.get("types") or [])), None)
    if setting:
        seen.append((today, setting))
    tests = [(a["start_date_local"][:10], a.get("name") or "FTP test") for a in rides
             if any(w in (a.get("name") or "").lower() for w in FTP_TEST_WORDS)]
    for d, w in seen:
        if w == hist[-1]["w"]:
            continue
        t = [x for x in tests if hist[-1]["d"] < x[0] <= d]
        when, src = t[-1] if t else (d, "intervals.icu FTP setting" if d == today else "FTP on your rides")
        hist.append({"d": when, "w": w, "src": src})
    return hist


def ftp_at(hist, d):
    """FTP in effect on day d (None before the baseline)."""
    return next((h["w"] for h in reversed(hist) if h["d"] <= d), None)


def run_estimates(acts, legs, as_of):
    """10 km estimates from the race run leg and the best fresh run of 4.8 km+, known by `as_of`."""
    est = []
    if "Run" in legs and legs["Run"][1]["dist"] and legs["Run"][1]["d"] <= as_of:
        r = legs["Run"][1]
        est.append(("sprint run leg off the bike", riegel(r["mov"], r["dist"], 10000)))
    fresh = [r for r in acts if r["sport"] == "Run" and not r["race"] and (r["dist"] or 0) >= 4800 and r["d"] <= as_of]
    if fresh:
        best = min(fresh, key=lambda r: r["pace"])
        est.append((f"best training run {best['d']} ({best['dist'] / 1000:.1f} km) +4% off-bike",
                    riegel(best["mov"], best["dist"], 10000) * 1.04))
    return est


def leg_times(acts, css_hist, thr_pace, mass, legs, t1, t2, as_of, ftp_hist):
    """Projected leg times using only what was known on `as_of` (same model as the main projection)."""
    css = css_at(css_hist, as_of, thr_pace)
    est = run_estimates(acts, legs, as_of)
    return {"Swim": (css + 4) * 15 if css else None, "T1": t1,
            "Bike": 40000 / bike_speed(0.80 * ftp_at(ftp_hist, as_of), mass) if ftp_at(ftp_hist, as_of) else None,
            "T2": t2, "Run": statistics.mean(t for _, t in est) if est else None}


def main():
    acts_raw = load("activities.json", [])
    wellness = load("wellness.json", [])
    athlete = load("athlete.json", {})
    curves = load("curves.json", {})
    events = load("events.json", [])
    state = load("sync_state.json", {})
    password = env("DASHBOARD_PASSWORD")
    if not password:
        sys.exit("Missing DASHBOARD_PASSWORD")
    today = date.today().isoformat()

    swim_set = next((s for s in athlete.get("sportSettings", []) if "Swim" in (s.get("types") or [])), {})
    thr_pace = 100 / swim_set["threshold_pace"] if swim_set.get("threshold_pace") else None
    weight = athlete.get("icu_weight") or athlete.get("weight")

    acts, flags, css_tests = [], [], []
    combined = None
    race_day_legs = []
    css_events = [e for e in events if "css" in (e.get("name") or "").lower()]
    css_event_acts = {e.get("paired_activity_id") for e in css_events}
    css_event_days = {e["start_date_local"][:10] for e in css_events if not e.get("paired_activity_id")}
    css_attempts = []   # dates of swims recognised as CSS tests, whether or not a result could be read
    old_ftp_rides = 0

    for a in acts_raw:
        t = a.get("type")
        if t in EXCLUDED_TYPES:
            continue
        d = a["start_date_local"][:10]
        if a.get("_note"):
            flags.append({"d": d, "kind": "Strava stub", "msg": f"{a.get('name', 'Activity')}: no data via API (Strava import)"})
            continue
        if is_combined_race(a):
            combined = a
            continue
        sport = SPORTS.get(t, "Other")
        hr = a.get("average_heartrate") or None
        iv = load(f"intervals/{a['id']}.json", {})
        row = {
            "id": a["id"], "d": d, "time": a["start_date_local"][11:16], "type": t, "sport": sport,
            "name": a.get("name") or t, "dist": a.get("distance"), "mov": a.get("moving_time") or 0,
            "el": a.get("elapsed_time"), "load": a.get("icu_training_load"), "hr": hr,
            "w": a.get("icu_average_watts"), "np": a.get("icu_weighted_avg_watts"),
            "ef": a.get("icu_efficiency_factor"), "dec": a.get("decoupling"), "src": a.get("source"),
            "race": d == COMBINED_RACE_DATE,
        }
        hrr = a.get("icu_hrr") or {}
        if hrr.get("start_bpm") and hrr.get("end_bpm"):
            # HR drop in the 60 s after the hardest effort; a bigger drop = fitter
            row["hrr"] = {"drop": hrr["start_bpm"] - hrr["end_bpm"], "from": hrr["start_bpm"]}
        if row["race"]:
            race_day_legs.append((a, row))
        if sport == "Bike" and a.get("icu_ftp") and d < FTP_FROM:
            old_ftp_rides += 1
        if sport == "Swim":
            row["swim"] = swim_set_pace(a, iv)
            if hr and row["swim"]["set"] and not row["swim"]["ow"]:
                row["mpb"] = (100 / row["swim"]["set"]) * 60 / hr  # metres per heartbeat, swimming lengths only
            # A CSS test: paired with a planned "CSS" workout, named "CSS", or on the day of an unpaired one
            if a["id"] in css_event_acts or "css" in (a.get("name") or "").lower() or d in css_event_days:
                css_attempts.append(d)
                c = css_from_test(a, iv, a.get("pool_length"))
                if c:
                    css_tests.append(c)
        if sport == "Run" and row["dist"]:
            row["pace"] = row["mov"] / row["dist"] * 1000
            row["long"] = row["dist"] >= LONG_RUN_M
            if hr:
                row["mpb"] = (row["dist"] / row["mov"]) * 60 / hr  # metres per heartbeat
        if sport in ("Run", "Bike") and not row["race"]:
            z2 = z2_benchmark(a, sport)
            if z2:
                row["z2"] = z2
        acts.append(row)

        # Data-quality flags
        name = row["name"]
        if row["src"] == "MANUAL":
            flags.append({"d": d, "kind": "Manual entry", "msg": f"{name}: no file, so no HR, power or intervals"})
        elif not hr and sport in ("Swim", "Bike", "Run", "Padel"):
            flags.append({"d": d, "kind": "Missing HR", "msg": f"{name}: no heart-rate data"})
        elif hr and hr < 100 and row["mov"] >= 1200 and sport in ("Bike", "Run"):
            flags.append({"d": d, "kind": "Suspect HR", "msg": f"{name}: avg HR {hr:.0f} looks too low (strap or optical dropout?)"})
        if sport == "Bike" and not row["w"] and row["src"] != "MANUAL":
            flags.append({"d": d, "kind": "No power", "msg": f"{name}: no power (outdoor ride without a power meter)"})
        if row["load"] is None and row["src"] != "MANUAL":
            flags.append({"d": d, "kind": "No load", "msg": f"{name}: no training load computed"})

    if combined:
        flags.append({"d": COMBINED_RACE_DATE, "kind": "Race file",
                      "msg": f"{combined.get('name')} ({combined['distance'] / 1000:.1f} km) is the whole sprint tri logged as one run. "
                             "Excluded from hours and run stats; the separate swim, bike and run leg files are used instead. "
                             "It also pollutes intervals.icu's run pace curve - consider changing its type there."})
    if old_ftp_rides:
        flags.append({"d": FTP_FROM, "kind": "Old FTP",
                      "msg": f"{old_ftp_rides} ride(s) before {FTP_FROM} carry an old FTP (250 W); ignored. From {FTP_FROM} the FTP is "
                             f"{FTP_BASELINE} W, then whatever intervals.icu records after each new test"})

    well_rows = []
    for w in wellness:
        eftp = next((s.get("eftp") for s in (w.get("sportInfo") or []) if s.get("type") == "Ride"), None)
        well_rows.append({"d": w["id"], "ctl": w.get("ctl"), "atl": w.get("atl"), "load": w.get("ctlLoad"), "rhr": w.get("restingHR"),
                          "sleep": (w["sleepSecs"] / 3600) if w.get("sleepSecs") else None,
                          "sleepScore": w.get("sleepScore"), "eftp": eftp})
        if w["id"] < today and not w.get("restingHR"):
            flags.append({"d": w["id"], "kind": "Missing wellness", "msg": "No resting HR recorded"})
        if w["id"] < today and not w.get("sleepSecs"):
            flags.append({"d": w["id"], "kind": "Missing wellness", "msg": "No sleep recorded"})

    # --- Plan compliance against the real intervals.icu calendar -------------
    by_day_sport = {}
    for r in acts:
        by_day_sport.setdefault((r["d"], r["sport"]), []).append(r["id"])
    used = set()
    plan, excluded_strength = [], 0
    for e in sorted((e for e in events if e.get("category") == "WORKOUT"), key=lambda e: e["start_date_local"]):
        if e.get("type") in EXCLUDED_TYPES:
            excluded_strength += 1
            continue
        d = e["start_date_local"][:10]
        sport = SPORTS.get(e.get("type"), "Other")
        status, act = None, e.get("paired_activity_id")
        if act:
            status = "done"
        else:
            for dd in (d,):
                cand = [i for i in by_day_sport.get((dd, sport), []) if i not in used]
                if cand:
                    status, act = "done (unpaired)", cand[0]
            if not status:
                for off in (-1, 1):
                    dd = (date.fromisoformat(d) + timedelta(days=off)).isoformat()
                    cand = [i for i in by_day_sport.get((dd, sport), []) if i not in used]
                    if cand and dd <= today:
                        status, act = f"moved ({'day before' if off < 0 else 'day after'})", cand[0]
                        break
        if act:
            used.add(act)
        if not status:
            status = "upcoming" if d > today else ("today" if d == today else "missed")
        plan.append({"d": d, "sport": sport, "name": e.get("name") or e.get("type"), "status": status, "act": act})

    # --- Race projection ---------------------------------------------------------
    assumptions = []
    css_hist = css_history(acts_raw, swim_set.get("threshold_pace"), sorted(set(css_attempts)), css_tests, today)
    css = css_at(css_hist, today, thr_pace)
    cur = css_hist[-1] if css_hist else None
    if not cur:
        css_src = "intervals.icu swim threshold pace (no CSS test found)"
    elif cur["src"] == "watch":
        css_src = (f"CSS test {cur['d']}, estimated from the watch's lengths (400 ~{cur['t400'] // 60}:{cur['t400'] % 60:02d}, "
                   f"200 ~{cur['t200'] // 60}:{cur['t200'] % 60:02d})")
    elif cur["src"] == "unchanged":
        css_src = f"CSS test {cur['d']}: intervals.icu swim threshold pace, unchanged after the test"
    else:
        css_src = f"intervals.icu swim threshold pace, set after the CSS test on {cur['d']}"
    # Tests whose result neither the watch nor a later intervals.icu change provides
    css_missed = [d for d in sorted(set(css_attempts)) if not any(h["d"] == d for h in css_hist)]
    swim_pace = css + 4 if css else None
    swim_t = swim_pace * 15 if swim_pace else None
    assumptions.append(f"Swim: 1500 m at CSS + 4 s/100 m. CSS from {css_src}. Wetsuit gain assumed to cancel sighting and the mass start.")

    mass = (weight or 75) + 9
    ftp_hist = ftp_history(acts_raw, athlete, today)
    ftp_now = ftp_hist[-1]
    race_w = 0.80 * ftp_now["w"]
    v = bike_speed(race_w, mass)
    bike_t = 40000 / v
    assumptions.append(f"Bike: 40 km flat, no wind, at 80% of FTP {ftp_now['w']} W (since {ftp_now['d']}, {ftp_now['src']}) = {race_w:.0f} W; CdA 0.32 m² (road bike, drops), "
                       f"Crr 0.005, rider {f'{weight:.0f} kg (intervals.icu)' if weight else '75 kg (no weight in intervals.icu)'} + 9 kg bike "
                       f"-> {v * 3.6:.1f} km/h.")

    legs = {SPORTS.get(a["type"]): (a, r) for a, r in race_day_legs}
    run_est = run_estimates(acts, legs, today)
    run_t = statistics.mean(t for _, t in run_est) if run_est else None
    assumptions.append("Run: 10 km = mean of " + "; ".join(f"{n} -> {int(t // 60)}:{int(t % 60):02d}" for n, t in run_est)
                       + ". Scaled with Riegel (exponent 1.06).")

    t1, t2, t1_src, t2_src = 180, 90, "default", "default"
    if {"Swim", "Bike", "Run"} <= legs.keys():
        def start(a): return datetime.fromisoformat(a["start_date_local"][:19])
        s, b, r = legs["Swim"][0], legs["Bike"][0], legs["Run"][0]
        mt1 = (start(b) - start(s)).total_seconds() - (s.get("elapsed_time") or 0)
        mt2 = (start(r) - start(b)).total_seconds() - (b.get("elapsed_time") or 0)
        if 30 < mt1 < 600:
            t1, t1_src = mt1, "gap between your sprint swim and bike files"
        if 20 < mt2 < 400:
            t2, t2_src = mt2, "gap between your sprint bike and run files"
    assumptions.append(f"Transitions: T1 {int(t1 // 60)}:{int(t1 % 60):02d} ({t1_src}), T2 {int(t2 // 60)}:{int(t2 % 60):02d} ({t2_src}).")

    budget = {"Swim": 32 * 60, "T1": 180, "Bike": 85 * 60, "T2": 90, "Run": 58 * 60 + 30}  # totals 3:00:00
    proj = {"Swim": swim_t, "T1": t1, "Bike": bike_t, "T2": t2, "Run": run_t}
    assumptions.append("Sub-3:00 budget (totals 3:00:00) used for the weakest link: swim 32:00, T1 3:00, bike 1:25:00, T2 1:30, run 58:30.")

    # Projection as it stood on each past day (only benchmarks known by then), for the trend chart.
    history = []
    d = date.fromisoformat(FTP_FROM)
    while d.isoformat() <= today:
        L = leg_times(acts, css_hist, thr_pace, mass, legs, t1, t2, d.isoformat(), ftp_hist)
        if all(v is not None for v in L.values()):
            history.append({"d": d.isoformat(), **{k: round(v) for k, v in L.items()}})
        d += timedelta(days=1)

    cross = []
    if "Swim" in legs and legs["Swim"][1]["dist"]:
        r = legs["Swim"][1]
        cross.append(f"Sprint swim leg: {r['dist']:.0f} m open water at {int(r['mov'] / r['dist'] * 100 // 60)}:{int(r['mov'] / r['dist'] * 100 % 60):02d}/100 m")
    if "Bike" in legs and legs["Bike"][1]["dist"]:
        r = legs["Bike"][1]
        cross.append(f"Sprint bike leg: {r['dist'] / 1000:.1f} km at {r['dist'] / r['mov'] * 3.6:.1f} km/h (no power recorded); "
                     f"at that speed 40 km = {int(40000 / (r['dist'] / r['mov']) // 60)} min")
    sens = (40000 / bike_speed(race_w + 10, mass) - bike_t)
    cross.append(f"Bike sensitivity: +10 W race power changes the bike split by {sens / 60:+.1f} min")

    # Typical load per training hour over the last 8 weeks, to express the weekly targets in hours
    recent = [r for r in acts if r["load"] and r["mov"] and r["d"] >= (date.today() - timedelta(days=56)).isoformat()]
    load_per_hour = sum(r["load"] for r in recent) / (sum(r["mov"] for r in recent) / 3600) if recent else None

    payload = {
        "generated": datetime.now().strftime("%Y-%m-%d %H:%M"), "today": today,
        "generatedUtc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "lastSync": state.get("last_run"),
        "race": {"date": RACE_DATE.isoformat(), "goal": GOAL_SECS, "lastSprint": LAST_SPRINT},
        "ftp": {"w": ftp_now["w"], "history": ftp_hist},
        "longRunM": LONG_RUN_M,
        "target": target_path(wellness, load_per_hour),
        "acts": acts, "well": well_rows, "plan": plan, "planExcludedStrength": excluded_strength,
        "css": {"history": css_hist, "threshold": thr_pace, "missed": css_missed},
        "curves": {"power": [{"id": c.get("id"), "label": power_label(c.get("id"), c.get("label")), "secs": c.get("secs"), "values": c.get("values")}
                             for c in ((curves.get("power_ride") or {}).get("list") or [])]},
        "projection": {"legs": proj, "budget": budget, "assumptions": assumptions, "cross": cross, "history": history},
        "flags": sorted(flags, key=lambda f: f["d"], reverse=True),
    }

    salt, iv = os.urandom(16), os.urandom(12)
    key = PBKDF2HMAC(algorithm=SHA256(), length=32, salt=salt, iterations=PBKDF2_ITER).derive(password.encode())
    ct = AESGCM(key).encrypt(iv, json.dumps(payload, separators=(",", ":")).encode(), None)
    blob = {"salt": base64.b64encode(salt).decode(), "iv": base64.b64encode(iv).decode(),
            "ct": base64.b64encode(ct).decode(), "iter": PBKDF2_ITER}

    html = ((ROOT / "template.html").read_text(encoding="utf-8")
            .replace("/*__BLOB__*/null", json.dumps(blob))
            .replace('/*__REPO__*/""', json.dumps(github_repo())))
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(html, encoding="utf-8")
    if "--debug-json" in sys.argv:
        (DATA / "payload_debug.json").write_text(json.dumps(payload, indent=1), encoding="utf-8")
    print(f"Built {OUT.relative_to(ROOT)}: {len(acts)} activities, {len(well_rows)} wellness days, "
          f"{len(plan)} planned sessions, {len(flags)} flags, CSS tests {len(css_tests)}")


if __name__ == "__main__":
    main()
