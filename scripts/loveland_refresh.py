#!/usr/bin/env python3
"""Refresh loveland.json (public ski + weather data only) for the Maree dashboard.

Sources
- Terrain and reported snowfall: Ski Loveland's own snow report page,
  https://skiloveland.com/snow-report/ (server-rendered HTML; falls back to the same
  content via the public WordPress REST endpoint for page 385).
- Mountain weather: Open-Meteo (no key), at Loveland's base (39.68, -105.90) with the
  elevation passed explicitly (3,292 m = 10,800 ft) so temperatures are for the mountain.

Safety: if a source fails or returns implausible values, the previous good values and
their old as-of time are kept. Nothing is invented and missing values stay missing.
Exit code is non-zero only when nothing at all could be refreshed AND no previous file exists,
or when the Loveland report could not be refreshed (so the failure shows up in Actions).
"""
import html
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

DENVER = ZoneInfo("America/Denver")
OUT = os.environ.get("LOVELAND_OUT", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "loveland.json"))
REPORT_URL = "https://skiloveland.com/snow-report/"
WP_URL = "https://skiloveland.com/wp-json/wp/v2/pages/385"
LAT, LON, ELEV_M = 39.680, -105.900, 3292
WX_URL = (
    f"https://api.open-meteo.com/v1/forecast?latitude={LAT}&longitude={LON}&elevation={ELEV_M}"
    "&current=temperature_2m,weather_code,wind_speed_10m,wind_direction_10m"
    "&daily=snowfall_sum,temperature_2m_max,temperature_2m_min"
    "&forecast_days=4&temperature_unit=fahrenheit&wind_speed_unit=mph&precipitation_unit=inch"
    "&timezone=America%2FDenver"
)
UA = "Mozilla/5.0 (compatible; maree-loveland-refresh; +https://github.com/mb2568/maree)"


def get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        if r.status != 200:
            raise RuntimeError(f"HTTP {r.status} for {url}")
        return r.read().decode("utf-8", "replace")


def text_of(fragment):
    t = re.sub(r"<[^>]+>", " ", fragment)
    return re.sub(r"\s+", " ", html.unescape(t)).strip()


def num(s):
    if s is None:
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", s.replace(",", ""))
    return float(m.group(0)) if m else None


def as_int_if_whole(x):
    if x is None:
        return None
    return int(x) if float(x).is_integer() else x


def parse_report(page):
    """Parse Loveland's snow report HTML. Raises ValueError if core fields are missing/implausible."""
    out = {}
    m = re.search(r"(\d{1,2}:\d{2}\s*[AP]M)\s*REPORT\s*(?:&#8211;|&ndash;|\u2013|-)\s*([A-Za-z]+)\s+(\d{1,2}),?\s+(\d{4})", page, re.I)
    if not m:
        raise ValueError("report heading (e.g. '6:00 AM REPORT - December 23 2026') not found")
    tlabel, mon, day, year = m.groups()
    dt = datetime.strptime(f"{mon} {day} {year} {tlabel.replace(' ', '').upper()}", "%B %d %Y %I:%M%p").replace(tzinfo=DENVER)
    out["report_label"] = f"{tlabel.replace(' ', ' ').upper()} report"
    out["report_time"] = dt.isoformat()

    # snowfall table: the <h1> value immediately before each "24 HOUR"/"48 HOUR"/"72 HOUR"/"TOTAL" label
    snow = {}
    a = page.find("report-8am")
    b = page.find("report-snowstake", a) if a >= 0 else -1
    snowtbl = page[a:b] if a >= 0 and b > a else page
    for key, label in (("new_24h_in", r"24\s*HOUR"), ("new_48h_in", r"48\s*HOUR"), ("new_72h_in", r"72\s*HOUR"), ("season_total_in", r"TOTAL")):
        mm = re.search(r"<h1(?:\s[^>]*)?>((?:(?!</h1>).)*)</h1>\s*<h5[^>]*>\s*<strong>\s*" + label + r"\s*</strong>", snowtbl, re.S | re.I)
        if mm:
            v = num(text_of(mm.group(1)))
            if v is not None and 0 <= v <= 2000:
                snow[key] = as_int_if_whole(v)
    out["snow"] = snow

    terr = {}
    for key, cls in (("mid_mtn_in", "mid-mtn-total"), ("lifts_open", "lifts-total"), ("trails_open", "trails-total"), ("acres_open", "acres-total")):
        mm = re.search(r'class="' + cls + r'"[^>]*>(.*?)</span>\s*</h1>\s*<h5[^>]*>(.*?)</h5>', page, re.S | re.I)
        if not mm:
            continue
        v = num(text_of(mm.group(1)))
        lab = text_of(mm.group(2))
        if v is not None:
            terr[key] = as_int_if_whole(v)
        if key != "mid_mtn_in":
            tot = re.search(r"of\s+([\d,]+)", lab, re.I)
            if tot:
                terr[key.replace("_open", "_total")] = int(tot.group(1).replace(",", ""))
    out["terrain"] = terr

    # Loveland's own "current conditions" (OpenSnow) shown on the same page, kept as a reference
    cur = {}
    i = page.find("forecast-current-day")
    if i >= 0:
        blk = page[i:i + 3000]
        d = re.search(r'class="weather-description"[^>]*>(.*?)</p>', blk, re.S)
        t = re.search(r'class="temp"[^>]*>\s*(-?\d+(?:\.\d+)?)\s*(?:&deg;|\u00b0)', blk, re.S)
        if d:
            cur["conditions"] = text_of(d.group(1))
        if t:
            cur["temp_f"] = as_int_if_whole(float(t.group(1)))
    if cur:
        out["loveland_current"] = cur

    # plausibility
    to, tt = terr.get("trails_open"), terr.get("trails_total")
    if to is None or tt is None:
        raise ValueError("trails open/total not found")
    if not (0 <= to <= tt) or not (20 <= tt <= 300):
        raise ValueError(f"implausible trails {to} of {tt}")
    for a, b, lo, hi in (("lifts_open", "lifts_total", 3, 40), ("acres_open", "acres_total", 100, 10000)):
        if a in terr and b in terr and not (0 <= terr[a] <= terr[b] and lo <= terr[b] <= hi):
            raise ValueError(f"implausible {a} {terr[a]} of {terr[b]}")
    now = datetime.now(DENVER)
    if dt > now + timedelta(hours=6) or dt < now - timedelta(days=240):
        raise ValueError(f"implausible report time {dt.isoformat()}")
    s = snow
    if "new_24h_in" in s and s["new_24h_in"] > 60:
        raise ValueError("implausible 24h snow")
    if "season_total_in" in s and "new_24h_in" in s and s["season_total_in"] + 0.01 < s["new_24h_in"]:
        raise ValueError("season total smaller than 24h snow")
    return out


def fetch_report():
    errs = []
    for url in (REPORT_URL, WP_URL):
        try:
            body = get(url)
            if url == WP_URL:
                body = json.loads(body)["content"]["rendered"]
            r = parse_report(body)
            r["report_source"] = url
            return r
        except Exception as e:  # try the next source
            errs.append(f"{url}: {e}")
    raise RuntimeError("; ".join(errs))


def fetch_weather():
    d = json.loads(get(WX_URL))
    cur = d["current"]
    daily = d.get("daily", {})
    w = {
        "source": "Open-Meteo",
        "source_url": WX_URL,
        "elevation_m": d.get("elevation"),
        "time": datetime.fromisoformat(cur["time"]).replace(tzinfo=DENVER).isoformat(),
        "temp_f": round(cur["temperature_2m"]) if cur.get("temperature_2m") is not None else None,
        "weather_code": cur.get("weather_code"),
    }
    if cur.get("wind_speed_10m") is not None:
        w["wind_mph"] = round(cur["wind_speed_10m"])
    if cur.get("wind_direction_10m") is not None:
        w["wind_dir_deg"] = cur["wind_direction_10m"]
    days = daily.get("time", [])
    today = datetime.now(DENVER).date().isoformat()
    if today in days:
        k = days.index(today)
        if daily.get("temperature_2m_max", [None] * len(days))[k] is not None:
            w["today_high_f"] = round(daily["temperature_2m_max"][k])
            w["today_low_f"] = round(daily["temperature_2m_min"][k])
        nxt = []
        for j in range(k + 1, min(k + 4, len(days))):
            v = daily.get("snowfall_sum", [None] * len(days))[j]
            if v is not None:
                nxt.append({"date": days[j], "snow_in": round(v, 1)})
        if nxt:
            w["next_days_snow"] = nxt
            w["next_3d_snow_in"] = round(sum(x["snow_in"] for x in nxt), 1)
    if w["temp_f"] is None or not (-60 <= w["temp_f"] <= 100):
        raise ValueError(f"implausible temperature {w['temp_f']}")
    if w.get("elevation_m") is not None and abs(w["elevation_m"] - ELEV_M) > 150:
        raise ValueError(f"elevation not applied ({w['elevation_m']} m)")
    return {k: v for k, v in w.items() if v is not None}


def main():
    prev = None
    if os.path.exists(OUT):
        try:
            with open(OUT) as f:
                prev = json.load(f)
        except Exception:
            prev = None
    data = dict(prev) if prev else {"resort": "Loveland Ski Area", "report_url": REPORT_URL}
    notes = []
    now_utc = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    ok_report = ok_wx = False

    try:
        rep = fetch_report()
        old_t = (prev or {}).get("report_time")
        if old_t and datetime.fromisoformat(rep["report_time"]) < datetime.fromisoformat(old_t):
            raise ValueError(f"fetched report {rep['report_time']} is older than stored {old_t}; keeping stored")
        for k in ("report_label", "report_time", "report_source", "snow", "terrain", "loveland_current"):
            if k in rep:
                data[k] = rep[k]
        data["report_fetched_at"] = now_utc
        ok_report = True
    except Exception as e:
        notes.append(f"report not refreshed: {e}")

    try:
        data["weather"] = fetch_weather()
        data["weather_fetched_at"] = now_utc
        ok_wx = True
    except Exception as e:
        notes.append(f"weather not refreshed: {e}")

    data["last_attempt_at"] = now_utc
    data["last_attempt_notes"] = notes
    if ok_report or ok_wx or prev:
        tmp = OUT + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, OUT)
    for n in notes:
        print("NOTE:", n, file=sys.stderr)
    print(json.dumps({k: data.get(k) for k in ("report_time", "terrain", "snow", "weather")}, indent=1))
    if not ok_report:
        sys.exit(1)


if __name__ == "__main__":
    main()
