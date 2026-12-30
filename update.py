"""Daily updater for the Red Mountain Pass snow and avalanche tracker.

Adds the latest complete days (America/Denver) to data.json:
  - Red Mountain Pass SNOTEL (NRCS 713:CO:SNTL, 11,060 ft / 3,371 m): snow depth, snow water equivalent, daily
    precipitation, temperature and snow density, from the NRCS AWDB REST API (no key needed), converted to metric.
  - Swamp Angel Study Plot (CSAS station CASWP, 3,368 m / 11,050 ft, via the CAIC weather station API): daily snow depth,
    snow water equivalent and precipitation (sum of hourly gauge readings) from hourly readings, the snow surface
    temperature worked out from its outgoing longwave radiation, and dew point. When Swamp Angel is out, surface temperature
    and dew point come from the Senator Beck Study Plot (USSBK, then CASBK).
  - Wind from three CAIC ridge-top stations: Putney (CAPTY, 3,757 m), Eagle (CAEGE, 3,917 m) and Kendall Mountain above
    Silverton (CAKDL, 3,982 m), plus the Senator Beck Study Plot (CSAS station CASBK, 3,714 m): daily average wind, peak
    gust and speed-weighted direction from hourly readings.
  - Reported avalanches in a box around Red Mountain Pass, from the CAIC avalanche observations API. Past seasons go to
    avalanches_history.json (written once, and refreshed each August).
  - Daily avalanche danger above, near and below treeline from the CAIC forecast for the zone that holds Red Mountain
    Pass, including past days.

Run by .github/workflows/update.yml every morning (Mountain time).
Safety: the script only appends contiguous days, refreshes the SNOTEL values for the last few days (NRCS sometimes revises
them), and never invents numbers: anything it can't get is left empty and retried on later runs.
"""
import datetime as dt
import html
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

DEN = ZoneInfo("America/Denver")
UA = "RedMountain-Snow tracker (github.com/bensontopher/RedMountain-Snow)"
DATA = "data.json"
HIST = "avalanches_history.json"
SEASON_START = "2026-10-01"
AWDB = ("https://wcc.sc.egov.usda.gov/awdbRestApi/services/v1/data?stationTriplets={t}"
        "&elements=WTEQ,SNWD,PRCP,TAVG,TMAX,TMIN,SNDN&duration=DAILY"
        "&beginDate={b}&endDate={e}&periodRef=END")
CAIC_API = "https://api.avalanche.state.co.us/api/v2"
CAIC_SITE = "https://avalanche.state.co.us"
WIND_STNS = {"put": "CAPTY", "egl": "CAEGE", "kdl": "CAKDL", "sbk": "CASBK"}   # Putney, Eagle, Kendall Mountain, Senator Beck
SA_STN = "CASWP"     # Swamp Angel Study Plot (CSAS): snow depth, SWE, precipitation gauge, longwave, dew point
SFC_STNS = ["USSBK", "CASBK"]  # snow surface temperature from outgoing longwave, in order of preference (Senator Beck plot)
# Swamp Angel's longwave pair is not used: in its feed the outgoing reading is often below the incoming one at night, which
# a snow surface under trees can't do, so the surface temperatures it gives come out far too cold.
DEW_STNS = ["CASWP", "USSBK", "CASBK"]  # dew point, in order of preference
DATA_VERSION = 3     # 2: second snow site switched from Senator Beck to Swamp Angel; 3: surface temperature back to Senator Beck
RED_MTN_PASS = (-107.7128, 37.8986)  # lon, lat: picks the CAIC forecast zone
BOX = dict(lat0=37.80, lat1=37.98, lon0=-107.80, lon1=-107.60)  # reported avalanches: Red Mountain Pass, Ironton to Silverton
SIGMA = 5.670374e-8
EMISSIVITY = 0.99
FILL_DAYS = 150   # how far back station gaps are retried

def fetch(url, tries=3, accept=None, timeout=90):
    last = None
    for i in range(tries):
        try:
            h = {"User-Agent": UA}
            if accept:
                h["Accept"] = accept
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
                return r.read().decode("utf-8", errors="replace")
        except Exception as e:
            last = e
            time.sleep(5 * (i + 1))
    raise RuntimeError(f"Could not fetch {url}: {last}")


def r1(x):
    return None if x is None else round(x, 1)


def f_to_c(f):
    return None if f is None else round((f - 32) * 5 / 9, 1)


# ---------- Red Mountain Pass SNOTEL (NRCS) ----------
RM_TRIPLET = "713:CO:SNTL"   # Red Mountain Pass, 3,371 m / 11,060 ft


def snotel(begin, end, triplet=RM_TRIPLET, p="rm"):
    j = json.loads(fetch(AWDB.format(t=triplet, b=begin, e=end)))
    if not j or "data" not in j[0]:
        raise RuntimeError("NRCS answer has no data")
    el = {}
    for e in j[0]["data"]:
        code = e["stationElement"]["elementCode"]
        unit = e["stationElement"].get("storedUnitCode")
        el[code] = ({v["date"][:10]: v.get("value") for v in e.get("values", [])}, unit)
    exp = {"SNWD": "in", "WTEQ": "in", "PRCP": "in", "TAVG": "degF", "TMAX": "degF", "TMIN": "degF"}
    for c, u in exp.items():
        if c in el and el[c][1] != u:
            raise RuntimeError(f"NRCS unit for {c} is {el[c][1]}, expected {u}")
    out, days = {}, set()
    for c in el:
        days |= set(el[c][0])
    for d in days:
        g = lambda c: el.get(c, ({}, None))[0].get(d)
        sn, sw, pr = g("SNWD"), g("WTEQ"), g("PRCP")
        out[d] = {
            p + "_depth_cm": None if sn is None else round(sn * 2.54, 1),
            p + "_swe_mm": None if sw is None else round(sw * 25.4, 1),
            p + "_prcp_mm": None if pr is None else round(pr * 25.4, 1),
            p + "_tavg_c": f_to_c(g("TAVG")), p + "_tmax_c": f_to_c(g("TMAX")), p + "_tmin_c": f_to_c(g("TMIN")),
            p + "_density_pct": g("SNDN"),
        }
    return out


# ---------- CAIC weather stations (hourly) ----------
_HOURLY = {}  # (station, local date) -> list of measurement dicts


def _val(m, k):
    v = (m.get(k) or {}).get("value") if isinstance(m.get(k), dict) else None
    return None if v is None else float(v)


def load_hourly(stn, d0, d1):
    """Cache hourly measurements for local days d0..d1 (inclusive), in week-long requests."""
    d = d0
    while d <= d1:
        e = min(d1, d + dt.timedelta(days=6))
        if all((stn, d + dt.timedelta(days=i)) in _HOURLY for i in range((e - d).days + 1)):
            d = e + dt.timedelta(days=1)
            continue
        a = dt.datetime.combine(d, dt.time(0), DEN).astimezone(dt.timezone.utc)
        b = dt.datetime.combine(e + dt.timedelta(days=1), dt.time(0), DEN).astimezone(dt.timezone.utc)
        f = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")
        url = f"{CAIC_API}/weather_stations/{stn}/measurements?measured_after={f(a)}&measured_before={f(b)}&units=metric"
        try:
            ms = json.loads(fetch(url))
        except Exception as ex:
            print(f"{stn} {d}..{e}: CAIC station data not reachable ({ex})")
            ms = None
        if isinstance(ms, list):
            for i in range((e - d).days + 1):
                _HOURLY[(stn, d + dt.timedelta(days=i))] = []
            for m in ms:
                t = dt.datetime.fromisoformat(m["measured_at"].replace("Z", "+00:00")).astimezone(DEN)
                if (stn, t.date()) in _HOURLY:
                    m["_hour"] = t.hour
                    _HOURLY[(stn, t.date())].append(m)
        d = e + dt.timedelta(days=1)


def hourly(stn, day):
    load_hourly(stn, day, day)
    return _HOURLY.get((stn, day))




def wind_day(stn, day, p):
    ms = hourly(stn, day)
    if not ms:
        return None
    for m in ms:
        u = (m.get("wind_speed_avg") or {}).get("units")
        if u not in (None, "km/h"):
            raise RuntimeError(f"CAIC wind unit changed: {u}")
    sp = [(_val(m, "wind_speed_avg"), _val(m, "wind_speed_gust"), _val(m, "wind_dir_avg")) for m in ms]
    s = [x for x, g, d in sp if x is not None and 0 <= x < 300]
    if len(s) < 12:
        return None
    gs = [g for x, g, d in sp if g is not None and 0 <= g < 400]
    u = v = 0.0
    for x, g, d in sp:
        if x is not None and d is not None:
            u += x * math.sin(math.radians(d))
            v += x * math.cos(math.radians(d))
    return {p + "_wind_kmh": r1(sum(s) / len(s)), p + "_gust_kmh": r1(max(gs)) if gs else None,
            p + "_wdir_deg": float(round((math.degrees(math.atan2(u, v)) + 360) % 360)) if (u or v) else None,
            p + "_hours": float(len(s))}


def lw_to_sfc(lw):
    if lw is None or lw < 100 or lw > 500:
        return None
    return (lw / (EMISSIVITY * SIGMA)) ** 0.25 - 273.15


def swamp_angel_day(day):
    """Swamp Angel snow depth and SWE at the end of the local day (last hourly reading after 20:00), daily precipitation
    (sum of hourly gauge readings, 18+ hours), surface temperature low from longwave (18+ hours) and dew point low
    (8+ hours), taking each hour from the first station in SFC_STNS / DEW_STNS that has it."""
    ms = hourly(SA_STN, day) or []
    o = {}
    for m in reversed([m for m in ms if m["_hour"] >= 20]):
        hs, sw = _val(m, "snow_height"), _val(m, "swe")
        if hs is not None and 0 <= hs < 1000 and "sa_depth_cm" not in o:
            o["sa_depth_cm"] = r1(hs)
        if sw is not None and 0 <= sw < 5000 and "sa_swe_mm" not in o:
            o["sa_swe_mm"] = r1(sw)
    p = {}
    for m in ms:
        u = (m.get("precip_1h") or {}).get("units")
        if u not in (None, "mm"):
            raise RuntimeError(f"CAIC precipitation unit changed: {u}")
        v = _val(m, "precip_1h")
        if v is not None and 0 <= v < 100:
            p[m["_hour"]] = v
    if len(p) >= 18:
        o["sa_prcp_mm"] = r1(sum(p.values()))
    sfc, dew = {}, {}
    for stn in SFC_STNS:
        for m in hourly(stn, day) or []:
            s = lw_to_sfc(_val(m, "longwave_out"))
            if s is not None and m["_hour"] not in sfc:
                sfc[m["_hour"]] = s
    for stn in DEW_STNS:
        for m in hourly(stn, day) or []:
            v = _val(m, "dew_point")
            if v is not None and -60 < v < 30 and m["_hour"] not in dew:
                dew[m["_hour"]] = v
    if len(sfc) >= 18:
        o["sfc_min_c"] = r1(min(sfc.values()))
    if len(dew) >= 8:
        o["td_min_c"] = r1(min(dew.values()))
    return o or None


# ---------- CAIC reported avalanches ----------
ASPECT = {"N": "North", "NE": "Northeast", "E": "East", "SE": "Southeast", "S": "South", "SW": "Southwest",
          "W": "West", "NW": "Northwest"}
TYPE = {"HS": "Hard slab", "SS": "Soft slab", "WS": "Wet slab", "L": "Dry loose", "WL": "Wet loose", "C": "Cornice fall",
        "I": "Ice fall", "SF": "Slush flow", "G": "Glide", "R": "Roof", "U": "Unknown"}
TRIGGER = {"N": "Natural", "NC": "Natural (cornice)", "NE": "Natural (earthquake)", "NI": "Natural (ice fall)",
           "NL": "Natural (loose)", "NS": "Natural (slab)", "NR": "Natural (rock fall)", "NO": "Natural (other)",
           "AS": "Skier", "AR": "Snowboarder", "AI": "Snowshoer / hiker", "AM": "Snowmobile", "AB": "Explosive (air blast)",
           "AE": "Explosive", "AA": "Artillery", "AL": "Avalauncher", "AC": "Cornice fall (human)", "AX": "Explosive",
           "AH": "Helicopter explosive", "AK": "Snowcat", "AV": "Vehicle", "AF": "Foot", "AW": "Wildlife", "AU": "Human (unknown)",
           "AO": "Human (other)", "AY": "Ski patrol", "AD": "Gas exploder", "AP": "Pickaxe", "U": "Unknown"}
BAND = {">TL": 2, "TL": 1, "<TL": 0}


def _len(v, unit):
    """Length as text the page reads: feet as 12' or inches as 6\"."""
    if v in (None, ""):
        return ""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return ""
    u = (unit or "").lower()
    if u in ("in", "inches", "inch"):
        return f'{round(v)}"'
    if u in ("cm",):
        return f'{round(v / 2.54)}"'
    if u in ("m", "meters", "metres"):
        return f"{round(v * 3.28084):,}'"
    return f"{round(v):,}'"  # feet


def caic_avalanches(since=None, until=None):
    q = {"r[latitude_gteq]": BOX["lat0"], "r[latitude_lteq]": BOX["lat1"], "r[longitude_gteq]": BOX["lon0"],
         "r[longitude_lteq]": BOX["lon1"], "per": 1000}
    if since:
        q["r[observed_at_gteq]"] = since
    if until:
        q["r[observed_at_lt]"] = until
    out, page = [], 1
    while True:
        q["page"] = page
        lst = json.loads(fetch(f"{CAIC_API}/avalanche_observations?" + urllib.parse.urlencode(q)))
        out += lst
        if len(lst) < 1000:
            break
        page += 1
    return out


def av_record(a):
    t = dt.datetime.fromisoformat(a["observed_at"].replace("Z", "+00:00")).astimezone(DEN)
    elev = html.unescape(a.get("elevation") or "").strip()
    zone = (a.get("backcountry_zone") or {}).get("title") or ""
    name = next((x for x in (a.get("path"), a.get("landmark"), a.get("location"), a.get("area")) if x and str(x).strip()), "")
    asp = ASPECT.get((a.get("aspect") or "").upper())
    title = str(name).strip() or (f"{asp}-facing slope" if asp else "Avalanche") + (f", {zone}" if zone else "")
    size = " ".join(x for x in (a.get("relative_size"), a.get("destructive_size")) if x)
    rep = (a.get("observation_report") or {}).get("external_canonical_report")
    ef = a.get("elevation_feet") or (a.get("start_zone_elevation") if (a.get("start_zone_elevation_units") or "ft") == "ft" else None)
    return dict(id=a["id"], url=rep or "", date=t.date().isoformat(), title=title[:120], area=zone,
                aspect=asp or "", band=BAND.get(elev), band_label=elev, elevation=_len(ef, "ft") if ef else "",
                type=TYPE.get((a.get("type_code") or "").upper(), ""), problem=(a.get("problem_type") or "").replace("Unknown", ""),
                trigger=TRIGGER.get((a.get("primary_trigger") or "").upper(), a.get("primary_trigger") or ""),
                size=size, depth=_len(a.get("crown_average"), a.get("crown_units")),
                width=_len(a.get("width_average"), a.get("width_units")),
                vertical=_len(a.get("vertical_average"), a.get("vertical_units")),
                number=a.get("number"), incident=bool(a.get("is_incident")),
                lat=a.get("latitude"), lng=a.get("longitude"))


def update_avalanches(data, today):
    try:
        lst = caic_avalanches(since="2026-08-01")
    except Exception as e:
        print(f"::warning::CAIC avalanche list not reachable ({e})")
        return False
    now = dt.datetime.now(DEN).date()
    recs = [av_record(a) for a in lst]
    recs = [r for r in recs if r["date"] <= now.isoformat()]  # a few CAIC records carry future (mistyped) dates
    recs.sort(key=lambda r: (r["date"], r["id"]), reverse=True)
    old = data.get("avalanches") or []
    if recs == old:
        return False
    data["avalanches"] = recs
    print(f"Avalanches this season in the Red Mountain box: {len(recs)} (was {len(old)})")
    return True


def ensure_history(today):
    """Write past seasons (to 2026-07-31) once; rewrite each October so the season just ended moves into history."""
    cutoff = dt.date(today.year if today.month >= 8 else today.year - 1, 8, 1)
    if os.path.exists(HIST):
        h = json.load(open(HIST, encoding="utf-8"))
        if h.get("until") == cutoff.isoformat():
            return False
    lst = caic_avalanches(until=cutoff.isoformat())
    recs = [av_record(a) for a in lst]
    recs = [r for r in recs if "2008-08-01" <= r["date"] < cutoff.isoformat()]
    recs.sort(key=lambda r: (r["date"], r["id"]), reverse=True)
    with open(HIST, "w", encoding="utf-8") as f:
        json.dump({"until": cutoff.isoformat(), "box": BOX, "avalanches": recs}, f, ensure_ascii=False, separators=(",", ":"))
    print(f"Wrote {HIST}: {len(recs)} past avalanches")
    return True


# ---------- CAIC danger ratings ----------
RATING = {"low": "L", "moderate": "M", "considerable": "C", "high": "H", "extreme": "X", "norating": "G"}


def _in_ring(x, y, ring):
    c = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            c = not c
        j = i
    return c


def _danger_fetch(query):
    """Day-1 danger record for the zone holding Red Mountain Pass from one CAIC forecast query, or None."""
    areas = json.loads(fetch(f"{CAIC_SITE}/avid/products/all/area?productType=avalancheforecast&{query}"))
    prods = json.loads(fetch(f"{CAIC_SITE}/avid/products/all?productType=avalancheforecast&{query}"))
    x, y = RED_MTN_PASS
    area_id = None
    for f in areas.get("features", []):
        g = f["geometry"]
        polys = [g["coordinates"]] if g["type"] == "Polygon" else g["coordinates"]
        if any(_in_ring(x, y, p[0]) for p in polys):
            area_id = f.get("id") or (f.get("properties") or {}).get("id")
            break
    fc = next((p for p in prods if p.get("type") == "avalancheforecast" and p.get("areaId") == area_id), None)
    if not fc:
        return None
    days = (fc.get("dangerRatings") or {}).get("days") or []
    probs = (fc.get("avalancheProblems") or {}).get("days") or []
    if not days:
        return None
    d = days[0]  # day 1 is the forecast for that day; day 2 is an outlook
    t = dt.datetime.fromisoformat(d["date"].replace("Z", "+00:00")).astimezone(DEN).date()
    r = {k: RATING.get(str(d.get(k, "")).lower()) for k in ("alp", "tln", "btl")}
    if not any(r.values()):
        return None  # noForecast
    return dict(date=t.isoformat(), above=r["alp"] or "G", near=r["tln"] or "G", below=r["btl"] or "G",
                problems=[p.get("type") for p in (probs[0] if probs else [])], issued=fc.get("issueDateTime"))


def update_danger(data, today):
    """The current forecast, plus past days: CAIC's feed answers for a past moment with ?datetime=, so each day is filled
    from the forecast that was in force at 2:30 pm that day (CAIC issues the next day's around 4:30 pm)."""
    stored = {d["date"]: d for d in data.get("danger", [])}
    changed = False

    def put(rec):
        nonlocal changed
        if rec and stored.get(rec["date"]) != rec:
            stored[rec["date"]] = rec
            changed = True
            print(f"{rec['date']}: CAIC danger above/near/below treeline {rec['above']}/{rec['near']}/{rec['below']}")

    try:
        put(_danger_fetch("includeExpired=true"))
    except Exception as e:
        print(f"::warning::CAIC forecast not reachable ({e})")
    d = dt.date.fromisoformat(data.get("danger_checked") or SEASON_START)
    checked = None
    while d < today:
        if d.isoformat() not in stored:
            t = dt.datetime.combine(d, dt.time(14, 30), DEN).astimezone(dt.timezone.utc)
            try:
                rec = _danger_fetch("datetime=" + t.strftime("%Y-%m-%dT%H:%M:%S.000Z"))
            except Exception as e:
                print(f"{d}: past CAIC forecast not reachable ({e}); will retry next run")
                break
            if rec and rec["date"] == d.isoformat():
                put(rec)
        checked = d
        d += dt.timedelta(days=1)
    if checked and checked.isoformat() != data.get("danger_checked"):
        data["danger_checked"] = checked.isoformat()
        changed = True
    if changed:
        data["danger"] = sorted(stored.values(), key=lambda d: d["date"])
    return changed


# ---------- main ----------
COLS = ["date", "rm_depth_cm", "rm_swe_mm", "rm_prcp_mm", "rm_tavg_c", "rm_tmax_c", "rm_tmin_c", "rm_density_pct",
        "sa_depth_cm", "sa_swe_mm", "sa_prcp_mm", "sfc_min_c", "td_min_c"] + [f"{p}_{k}" for p in WIND_STNS for k in ("wind_kmh", "gust_kmh", "wdir_deg", "hours")]
SA_COLS = ["sa_depth_cm", "sa_swe_mm", "sa_prcp_mm", "sfc_min_c", "td_min_c"]


def station_fill(row, d):
    """Fill missing station values (Swamp Angel and the wind stations) for one row. True if anything changed."""
    before = dict(row)
    if any(row.get(c) is None for c in SA_COLS):
        s = swamp_angel_day(d)
        if s:
            row.update({k: v for k, v in s.items() if row.get(k) is None})
    for p, stn in WIND_STNS.items():
        if row.get(p + "_wind_kmh") is None:
            w = wind_day(stn, d, p)
            if w:
                row.update(w)
    return row != before


def main():
    data = json.load(open(DATA, encoding="utf-8")) if os.path.exists(DATA) else {}
    data.setdefault("rows", [])
    rows = data["rows"]
    if data.get("v") != DATA_VERSION:
        # the second snow site moved from Senator Beck to Swamp Angel (v2), and the surface temperature went back to the
        # Senator Beck radiometers (v3): drop the old columns and refill the surface values
        for r in rows:
            for c in ("sb_depth_cm", "sb_swe_mm", "sfc_min_c", "td_min_c"):
                r.pop(c, None)
            for c in SA_COLS:
                r.setdefault(c, None)
        data["v"] = DATA_VERSION
        print("Data file moved to version", DATA_VERSION)
    by_date = {r["date"]: r for r in rows}
    today = dt.datetime.now(DEN).date()
    yesterday = today - dt.timedelta(days=1)
    start = (dt.date.fromisoformat(rows[-1]["date"]) - dt.timedelta(days=3)) if rows else dt.date.fromisoformat(SEASON_START)
    days = [start + dt.timedelta(days=i) for i in range((yesterday - start).days + 1)]
    try:
        sn = snotel(days[0].isoformat(), yesterday.isoformat()) if days else {}
    except Exception as e:
        print(f"::warning::NRCS SNOTEL data not reachable ({e}); days will be added on the next run")
        sn = {}
    changed = []
    for d in days:
        k = d.isoformat()
        g = sn.get(k)
        if k not in by_date:
            if not g or g["rm_depth_cm"] is None or g["rm_tavg_c"] is None:
                print(f"{k}: Red Mountain Pass daily values not published yet - skipped.")
                break
            row = {c: None for c in COLS}
            row["date"] = k
            rows.append(row)
            by_date[k] = row
        row = by_date[k]
        before = dict(row)
        if g:
            for c, v in g.items():
                if v is not None:
                    row[c] = float(v)
        if row != before:
            changed.append(k)
    rows.sort(key=lambda r: r["date"])
    # station values (CAIC keeps the hourly record), new days and any gaps up to FILL_DAYS back
    gaps = [r for r in rows if (today - dt.date.fromisoformat(r["date"])).days <= FILL_DAYS
            and any(r.get(c) is None for c in SA_COLS + [p + "_wind_kmh" for p in WIND_STNS])]
    if gaps:
        # load each station only over the days it is missing (Eagle and Kendall can be down for weeks)
        need = {SA_STN: SA_COLS, "USSBK": ["sfc_min_c", "td_min_c"], "CASBK": ["sfc_min_c", "td_min_c"],
                **{stn: [p + "_wind_kmh"] for p, stn in WIND_STNS.items()}}
        for stn, cols in need.items():
            miss = [r["date"] for r in gaps if any(r.get(c) is None for c in cols)]
            if miss:
                load_hourly(stn, dt.date.fromisoformat(miss[0]), dt.date.fromisoformat(miss[-1]))
        for r in gaps:
            if station_fill(r, dt.date.fromisoformat(r["date"])) and r["date"] not in changed:
                changed.append(r["date"])
        changed.sort()
    av_changed = update_avalanches(data, today)
    try:
        h_changed = ensure_history(today)
    except Exception as e:
        print(f"::warning::avalanche history not written ({e})")
        h_changed = False
    dg_changed = update_danger(data, today)
    if not (changed or av_changed or dg_changed):
        print("No new data." + (" (history file written)" if h_changed else ""))
        return
    data["updated"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(DATA, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    for k in changed[-7:]:
        r = by_date[k]
        print(f"{k}: Red Mountain Pass depth {r['rm_depth_cm']} cm, SWE {r['rm_swe_mm']} mm, precip {r['rm_prcp_mm']} mm, "
              f"{r['rm_tavg_c']} °C | Swamp Angel depth {r.get('sa_depth_cm')} cm, SWE {r.get('sa_swe_mm')} mm, precip {r.get('sa_prcp_mm')} mm, "
              f"surface min {r.get('sfc_min_c')} °C | wind Putney {r.get('put_wind_kmh')}, Eagle {r.get('egl_wind_kmh')}, "
              f"Kendall {r.get('kdl_wind_kmh')}, Senator Beck {r.get('sbk_wind_kmh')} km/h")
    if len(changed) > 7:
        print(f"... and {len(changed) - 7} earlier days")


if __name__ == "__main__":
    main()
