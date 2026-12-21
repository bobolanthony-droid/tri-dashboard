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
RACES = [
    {"id": "boxend", "name": "Box End Sprint", "full": "ATW Box End Sprint, Bedford", "prio": "B", "date": "2027-05-23",
     "dist": "750 m / 26 km / 5 km"},
    {"id": "lake62", "name": "Lake 62 Olympic", "full": "Cotswolds Lake 62 Summer Events", "prio": "A", "date": "2027-06-26",
     "dist": "1500 m / 39 km / 10.5 km", "note": "first Olympic, stretch goal sub 3:00"},
]
A_RACE_DAY = date.fromisoformat(RACES[-1]["date"])
SWIM_M, BIKE_M, RUN_M = 1500, 39000, 10500      # A-race distances, used by the estimate
GOAL_SECS = 3 * 3600
LAST_SPRINT = "1:28"
FTP_FROM = "2026-10-05"                 # FTP values before this date are ignored
FTP_BASELINE = 176                      # Zwift ramp test on FTP_FROM
# Working FTP confirmed by the athlete: replaces the 201 W the 15 Nov ramp test gave. FTPs recorded up to
# FTP_CONFIRMED_ON are ignored; a different value in intervals.icu after that is picked up automatically.
FTP_WORKING, FTP_WORKING_FROM, FTP_CONFIRMED_ON = 190, "2026-11-15", "2026-12-21"
FTP_TEST_WORDS = ("ramp test", "ftp test")
COMBINED_RACE_DATE = "2026-09-13"       # sprint tri logged as one 26.7 km "run"
RACE_DAYS = {COMBINED_RACE_DATE} | {r["date"] for r in RACES}
LONG_RUN_M = 6000                       # runs at/above this count as "longer"
SWIM_REST_FACTOR = 1.35                 # a length slower than 1.35x median includes rest
PBKDF2_ITER = 310_000
Z2_WARMUP_S = 300                       # ignore the first 5 min (HR still rising)
Z2_MIN_S = 300                          # a session needs 5+ min in the Z2 band to count
# Training plan: Mon-Sun weeks. "hours" is the weekly target range, one entry per week of the phase, with the
# last entry repeating. Padel counts, races don't. "pause" phases have no target: anything done is a bonus. Easy weeks aim for the bottom of the phase's range.
PHASES = [
    {"name": "Planned pause", "from": "2026-12-21", "to": "2027-01-03", "hours": [(0, 0)], "pause": True},
    {"name": "Base", "from": "2027-01-04", "to": "2027-02-14", "hours": [(2, 3)]},
    {"name": "Build", "from": "2027-02-15", "to": "2027-04-11", "hours": [(3, 3.5)]},
    {"name": "Sprint-specific", "from": "2027-04-12", "to": "2027-05-16", "hours": [(3.5, 4)]},
    {"name": "Race week, Box End", "from": "2027-05-17", "to": "2027-05-23", "hours": [(1.5, 1.5)], "race": "boxend"},
    {"name": "Recover", "from": "2027-05-24", "to": "2027-05-30", "hours": [(1.5, 2)]},
    {"name": "Olympic block", "from": "2027-05-31", "to": "2027-06-13", "hours": [(4, 4)]},
    {"name": "Taper and race, Lake 62", "from": "2027-06-14", "to": "2027-06-26", "hours": [(2.5, 2.5), (1.5, 1.5)], "race": "lake62"},
]
EASY_WEEKS = {"2027-01-11", "2027-02-08", "2027-03-08", "2027-04-05", "2027-05-03"}
PLAN_LOAD_PER_HOUR = 55                 # average load per training hour, 26 Oct - 20 Dec 2026, padel included

# Milestones: best session in the last MILESTONE_DAYS days, frozen at each deadline. Metrics are in milestone_values().
MILESTONE_DAYS = 42
MILESTONES = [
    {"by": "2027-02-14", "items": [("run_km", 8, "Run 8 km"), ("ride_min", 75, "Ride 75 min"), ("swim_m", 1800, "Swim session 1.8 km")]},
    {"by": "2027-04-11", "items": [("run_km", 10, "Run 10 km"), ("ride_min", 90, "Ride 90 min"), ("swim_m", 2000, "Swim session 2 km")]},
    {"by": "2027-05-16", "items": [("swim_cont_m", 1500, "Swim 1500 m continuous"), ("ride_out_km", 40, "Outdoor ride 40 km"),
                                   ("ow_count", 2, "2 open-water swims")]},
    {"by": "2027-06-13", "items": [("ow_m", 1500, "Open-water swim 1500 m"), ("brick_km", 5, "Brick with a 5-6 km run")]},
]
BRICK_GAP_MIN = 30                      # a run starting within this many minutes of a ride's end is a brick
OW_PAUSE_MAX_S = 60                     # an open-water swim paused for longer than this isn't continuous

# Written verdicts. Update the date whenever you change one: the page flags any older than 4 weeks.
PROJECTION = {"date": "2026-12-21", "confidence": "low",
              "legs": [("Swim", 31, 33), ("Transitions", 5, 5), ("Bike", 83, 87), ("Run", 61, 65)]}   # minutes
WEAKEST = {"date": "2026-12-21", "leg": "Run", "title": "Run endurance",
           "text": "Your longest run in the 6 weeks to 21 Dec was 6.7 km, and Lake 62 finishes with 10.5 km."}

SPORTS = {
    "Swim": "Swim", "OpenWaterSwim": "Swim",
    "Ride": "Bike", "VirtualRide": "Bike", "MountainBikeRide": "Bike", "GravelRide": "Bike",
    "TrackRide": "Bike", "Cyclocross": "Bike",
    "Run": "Run", "VirtualRun": "Run", "TrailRun": "Run",
    "Padel": "Padel",
}
EXCLUDED_TYPES = {"WeightTraining"}     # strength is not logged, so it is never counted or shown as missed


def is_strength(x):
    """By type, or by name when the type isn't one of our sports (a "strength endurance" ride stays a ride)."""
    return x.get("type") in EXCLUDED_TYPES or (
        x.get("type") not in SPORTS and bool(re.search(r"\b(strength|gym|weights)\b", (x.get("name") or "").lower())))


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
    """The watch logs a whole triathlon as one long "run" next to the separate leg files."""
    return (a["start_date_local"][:10] in RACE_DAYS and a.get("type") == "Run"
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


def swim_continuous(a, iv):
    """Longest distance swum without a rest. The watch folds a wall rest into a length, so a length slower
    than SWIM_REST_FACTOR x the median pace ends the block, as does a recorded rest."""
    if a["type"] == "OpenWaterSwim":
        paused = (a.get("elapsed_time") or 0) - (a.get("moving_time") or 0)
        return a.get("distance") if paused <= OW_PAUSE_MAX_S else None
    lens = swim_lengths(iv)
    if not lens:
        return None
    med = statistics.median(x["moving_time"] / x["distance"] for x in lens)
    best = cur = 0
    for x in iv.get("icu_intervals") or []:
        dist, secs = x.get("distance") or 0, x.get("moving_time") or 0
        cur += dist
        best = max(best, cur)
        if not dist or secs / dist > SWIM_REST_FACTOR * med:
            cur = 0
    pool = a.get("pool_length")   # lengths are logged as 24-26 m, so round to whole ones
    return round(best / pool) * pool if pool else best


def milestone_values(acts, lo, hi):
    """Best {metric: (value, day)} from training sessions between lo and hi; races don't count."""
    xs = [r for r in acts if lo <= r["d"] <= hi and not r["race"]]
    best = {}

    def offer(k, v, d):
        if v and v > best.get(k, (0, None))[0]:
            best[k] = (v, d)

    rides = [r for r in xs if r["sport"] == "Bike"]
    for r in xs:
        if r["sport"] == "Run":
            offer("run_km", (r["dist"] or 0) / 1000, r["d"])
            start = datetime.fromisoformat(r["start"])
            for b in rides:
                gap = (start - datetime.fromisoformat(b["start"])).total_seconds() - (b["el"] or b["mov"])
                if -120 <= gap <= BRICK_GAP_MIN * 60:
                    offer("brick_km", (r["dist"] or 0) / 1000, r["d"])
        elif r["sport"] == "Bike":
            offer("ride_min", r["mov"] / 60, r["d"])
            if r["type"] != "VirtualRide" and not r["indoor"]:
                offer("ride_out_km", (r["dist"] or 0) / 1000, r["d"])
        elif r["sport"] == "Swim":
            offer("swim_m", r["dist"], r["d"])
            offer("swim_cont_m", r["swim"]["cont"], r["d"])
            if r["type"] == "OpenWaterSwim":
                offer("ow_m", r["dist"], r["d"])
    ow = [r["d"] for r in xs if r["type"] == "OpenWaterSwim"]
    if ow:
        best["ow_count"] = (len(ow), max(ow))
    return best


def milestones(acts, today):
    out = []
    for m in MILESTONES:
        end = min(today, m["by"])
        lo = (date.fromisoformat(end) - timedelta(days=MILESTONE_DAYS - 1)).isoformat()
        vals = milestone_values(acts, lo, end)
        out.append({"by": m["by"], "items": [
            {"k": k, "label": label, "target": target, "now": round(vals[k][0], 2) if k in vals else 0,
             "d": vals[k][1] if k in vals else None} for k, target, label in m["items"]]})
    return out


def plan_weeks():
    """One row per Mon-Sun week of the plan with its target hours; easy weeks aim for the bottom of the range."""
    rows = []
    for i, ph in enumerate(PHASES):
        w, n = date.fromisoformat(ph["from"]), 0
        while w.isoformat() <= ph["to"]:
            lo, hi = ph["hours"][min(n, len(ph["hours"]) - 1)]
            easy = w.isoformat() in EASY_WEEKS
            end = min(w + timedelta(days=6), date.fromisoformat(ph["to"]))
            race = next((r for r in RACES if w.isoformat() <= r["date"] <= end.isoformat()), None)
            rows.append({"w": w.isoformat(), "phase": i, "lo": lo, "hi": lo if easy else hi, "easy": easy, "pause": bool(ph.get("pause")),
                         "race": race["date"] if race else None})
            w, n = w + timedelta(days=7), n + 1
    return rows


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


def target_path(wellness, weeks):
    """The daily CTL the plan's own hours lead to, using intervals.icu's formula (CTL moves toward the day's
    load by 1 - e^(-1/42)). Each week's load is the middle of its hour range x PLAN_LOAD_PER_HOUR, spread
    evenly over its days before any race. The races' own load is left out."""
    first = weeks[0]["w"]
    before = [w for w in wellness if w["id"] < first and w.get("ctl") is not None]
    if not before:
        return None
    ctl = start = before[-1]["ctl"]
    atl = before[-1].get("atl") or ctl
    path, rows, race_ctl, race_form = [[(date.fromisoformat(first) - timedelta(days=1)).isoformat(), round(ctl, 1)]], [], None, None
    for w in weeks:
        d0 = date.fromisoformat(w["w"])
        total = (w["lo"] + w["hi"]) / 2 * PLAN_LOAD_PER_HOUR
        n = (date.fromisoformat(w["race"]) - d0).days if w["race"] else 7
        for i in range(7):
            d = d0 + timedelta(days=i)
            if d > A_RACE_DAY:
                break
            if d == A_RACE_DAY:   # race morning: the fitness and form carried in from the day before
                race_ctl, race_form = ctl, ctl - atl
                path.append([d.isoformat(), round(ctl, 1)])
                break
            load = total / n if i < n else 0
            ctl += (load - ctl) * (1 - math.exp(-1 / 42))
            atl += (load - atl) * (1 - math.exp(-1 / 7))
            path.append([d.isoformat(), round(ctl, 1)])
        rows.append({**w, "load": 5 * round(total / 5), "ctl": round(ctl, 1)})
    pauses = [w for w in weeks if w["pause"]]
    low = dict(path)[(date.fromisoformat(pauses[-1]["w"]) + timedelta(days=6)).isoformat()] if pauses else None
    peak_day, peak = max(path, key=lambda x: x[1])
    return {"from": first, "start": round(start, 1), "low": low, "peak": peak, "peakDay": peak_day, "raceDay": A_RACE_DAY.isoformat(),
            "race": round(race_ctl, 1), "raceForm": round(race_form), "loadPerHour": PLAN_LOAD_PER_HOUR, "path": path, "weeks": rows}


def ftp_history(acts_raw, athlete, today):
    """FTP over time: the baseline, the confirmed working FTP, then intervals.icu's FTP as recorded on each
    ride after FTP_CONFIRMED_ON plus the current Ride setting. A test ride still carries the old FTP, so a new value is dated to the latest
    ramp/FTP test since the previous change, or else to the day it first appears."""
    hist = [{"d": FTP_FROM, "w": FTP_BASELINE, "src": "Zwift ramp test"},
            {"d": FTP_WORKING_FROM, "w": FTP_WORKING, "src": "your working FTP, set after the ramp test"}]
    rides = sorted((a for a in acts_raw if SPORTS.get(a.get("type")) == "Bike" and a["start_date_local"][:10] > FTP_CONFIRMED_ON),
                   key=lambda a: a["start_date_local"])
    seen = [(a["start_date_local"][:10], a["icu_ftp"]) for a in rides if a.get("icu_ftp")]
    setting = next((x.get("ftp") for x in athlete.get("sportSettings", []) if "Ride" in (x.get("types") or [])), None)
    if setting and today >= FTP_CONFIRMED_ON:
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
    """A-race run estimates from the race run leg and the best fresh run of 4.8 km+, known by `as_of`."""
    est = []
    if "Run" in legs and legs["Run"][1]["dist"] and legs["Run"][1]["d"] <= as_of:
        r = legs["Run"][1]
        est.append(("sprint run leg off the bike", riegel(r["mov"], r["dist"], RUN_M)))
    fresh = [r for r in acts if r["sport"] == "Run" and not r["race"] and (r["dist"] or 0) >= 4800 and r["d"] <= as_of]
    if fresh:
        best = min(fresh, key=lambda r: r["pace"])
        est.append((f"best training run {best['d']} ({best['dist'] / 1000:.1f} km) +4% off-bike",
                    riegel(best["mov"], best["dist"], RUN_M) * 1.04))
    return est


def leg_times(acts, css_hist, thr_pace, mass, legs, t1, t2, as_of, ftp_hist):
    """Estimated leg times using only what was known on `as_of`."""
    css = css_at(css_hist, as_of, thr_pace)
    est = run_estimates(acts, legs, as_of)
    return {"Swim": (css + 4) * SWIM_M / 100 if css else None, "T1": t1,
            "Bike": BIKE_M / bike_speed(0.80 * ftp_at(ftp_hist, as_of), mass) if ftp_at(ftp_hist, as_of) else None,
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
    combined = []
    race_day_legs = []
    css_events = [e for e in events if "css" in (e.get("name") or "").lower()]
    css_event_acts = {e.get("paired_activity_id") for e in css_events}
    css_event_days = {e["start_date_local"][:10] for e in css_events if not e.get("paired_activity_id")}
    css_attempts = []   # dates of swims recognised as CSS tests, whether or not a result could be read
    old_ftp_rides = 0

    for a in acts_raw:
        t = a.get("type")
        if is_strength(a):
            continue
        d = a["start_date_local"][:10]
        if a.get("_note"):
            flags.append({"d": d, "kind": "Strava stub", "msg": f"{a.get('name', 'Activity')}: no data via API (Strava import)"})
            continue
        if is_combined_race(a):
            combined.append(a)
            continue
        sport = SPORTS.get(t, "Other")
        hr = a.get("average_heartrate") or None
        iv = load(f"intervals/{a['id']}.json", {})
        row = {
            "id": a["id"], "d": d, "start": a["start_date_local"][:19], "indoor": bool(a.get("trainer")), "type": t, "sport": sport,
            "name": a.get("name") or t, "dist": a.get("distance"), "mov": a.get("moving_time") or 0,
            "el": a.get("elapsed_time"), "load": a.get("icu_training_load"), "hr": hr,
            "w": a.get("icu_average_watts"), "np": a.get("icu_weighted_avg_watts"),
            "ef": a.get("icu_efficiency_factor"), "dec": a.get("decoupling"), "src": a.get("source"),
            "race": d in RACE_DAYS,
        }
        hrr = a.get("icu_hrr") or {}
        if hrr.get("start_bpm") and hrr.get("end_bpm"):
            # HR drop in the 60 s after the hardest effort; a bigger drop = fitter
            row["hrr"] = {"drop": hrr["start_bpm"] - hrr["end_bpm"], "from": hrr["start_bpm"]}
        if d == COMBINED_RACE_DATE:   # the last sprint feeds the estimate
            race_day_legs.append((a, row))
        if sport == "Bike" and a.get("icu_ftp") and d < FTP_FROM:
            old_ftp_rides += 1
        if sport == "Swim":
            row["swim"] = {**swim_set_pace(a, iv), "cont": swim_continuous(a, iv)}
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

    for a in combined:
        flags.append({"d": a["start_date_local"][:10], "kind": "Race file",
                      "msg": f"{a.get('name')} ({a['distance'] / 1000:.1f} km) is a whole triathlon logged as one run. "
                             "Excluded from hours, run totals and run load; the separate swim, bike and run leg files are used instead. "
                             "It also pollutes intervals.icu's run pace curve - consider changing its type there."})
    if old_ftp_rides:
        flags.append({"d": FTP_FROM, "kind": "Old FTP",
                      "msg": f"{old_ftp_rides} ride(s) before {FTP_FROM} carry an old FTP (250 W); ignored. The working FTP is "
                             f"{FTP_WORKING} W, until intervals.icu records a new one"})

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
        if is_strength(e):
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

    # --- Benchmark estimate for the A race (trend only; the projection itself is PROJECTION) ---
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
    swim_t = swim_pace * SWIM_M / 100 if swim_pace else None
    assumptions.append(f"Swim: {SWIM_M} m at CSS + 4 s/100 m. CSS from {css_src}. Wetsuit gain assumed to cancel sighting and the mass start.")

    mass = (weight or 75) + 9
    ftp_hist = ftp_history(acts_raw, athlete, today)
    ftp_now = ftp_hist[-1]
    race_w = 0.80 * ftp_now["w"]
    v = bike_speed(race_w, mass)
    bike_t = BIKE_M / v
    assumptions.append(f"Bike: {BIKE_M / 1000:g} km flat, no wind, at 80% of FTP {ftp_now['w']} W (since {ftp_now['d']}, {ftp_now['src']}) = {race_w:.0f} W; CdA 0.32 m² (road bike, drops), "
                       f"Crr 0.005, rider {f'{weight:.0f} kg (intervals.icu)' if weight else '75 kg (no weight in intervals.icu)'} + 9 kg bike "
                       f"-> {v * 3.6:.1f} km/h.")

    legs = {SPORTS.get(a["type"]): (a, r) for a, r in race_day_legs}
    run_est = run_estimates(acts, legs, today)
    run_t = statistics.mean(t for _, t in run_est) if run_est else None
    assumptions.append(f"Run: {RUN_M / 1000:g} km = mean of " + "; ".join(f"{n} -> {int(t // 60)}:{int(t % 60):02d}" for n, t in run_est)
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

    legs_now = {"Swim": swim_t, "T1": t1, "Bike": bike_t, "T2": t2, "Run": run_t}

    # The estimate as it stood on each past day (only benchmarks known by then), for the trend chart.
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
                     f"at that speed {BIKE_M / 1000:g} km = {int(BIKE_M / (r['dist'] / r['mov']) // 60)} min")
    sens = (BIKE_M / bike_speed(race_w + 10, mass) - bike_t)
    cross.append(f"Bike sensitivity: +10 W race power changes the bike split by {sens / 60:+.1f} min")

    weeks = plan_weeks()
    payload = {
        "generated": datetime.now().strftime("%Y-%m-%d %H:%M"), "today": today,
        "generatedUtc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "lastSync": state.get("last_run"),
        "races": RACES, "goal": GOAL_SECS, "lastSprint": LAST_SPRINT,
        "phases": [{k: ph.get(k) for k in ("name", "from", "to", "hours", "race", "pause")} for ph in PHASES], "planWeeks": weeks,
        "milestones": {"days": MILESTONE_DAYS, "groups": milestones(acts, today)},
        "projection": PROJECTION, "weakest": WEAKEST,
        "ftp": {"w": ftp_now["w"], "history": ftp_hist},
        "longRunM": LONG_RUN_M,
        "target": target_path(wellness, weeks),
        "acts": acts, "well": well_rows, "plan": plan, "planExcludedStrength": excluded_strength,
        "css": {"history": css_hist, "threshold": thr_pace, "missed": css_missed},
        "curves": {"power": [{"id": c.get("id"), "label": power_label(c.get("id"), c.get("label")), "secs": c.get("secs"), "values": c.get("values")}
                             for c in ((curves.get("power_ride") or {}).get("list") or [])]},
        "estimate": {"legs": legs_now, "assumptions": assumptions, "cross": cross, "history": history},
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
