#!/usr/bin/env python3
"""
Daily Weather and News Mailer  (single file, standard library only)

One run = one e-mail. There is no menu and no prompt, so it works unattended
(GitHub Actions, cron, Task Scheduler).

Flow
  1. Read credentials from environment variables (GitHub Secrets) or a local .env file
  2. Fetch live weather from Open-Meteo (no API key needed)
  3. Fetch the top 2 international and top 2 Indian headlines from NewsAPI
     (public RSS feeds are used automatically as a backup)
  4. Optionally summarise each headline in one or two lines with Groq
  5. Build a table based e-mail and send it through Gmail SMTP

Run locally:   python weather.py            (sends the mail)
               python weather.py --dry-run  (builds weather_preview.html, sends nothing)
"""

import argparse
import html
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parsedate_to_datetime
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python < 3.9
    ZoneInfo = None

# =============================================================================
# CONFIGURATION
# Location settings can be overridden with environment variables of the same name.
# Credentials are NEVER written here; they come from the environment / .env file.
# =============================================================================

LATITUDE = float(os.environ.get("LATITUDE") or 11.0168)
LONGITUDE = float(os.environ.get("LONGITUDE") or 76.9558)
LOCATION_NAME = os.environ.get("LOCATION_NAME") or "Coimbatore, Tamil Nadu, India"
TIMEZONE = os.environ.get("TIMEZONE") or "Asia/Kolkata"

NEWS_PER_SECTION = 2

# NewsAPI (https://newsapi.org). International = these publishers; India = country "in".
NEWSAPI_URL = "https://newsapi.org/v2/top-headlines"
NEWSAPI_INTERNATIONAL_SOURCES = "bbc-news,al-jazeera-english,associated-press,reuters"
NEWSAPI_INDIA_COUNTRY = "in"

# Backup only: used if NEWS_API_KEY is missing or NewsAPI fails. Tried in order.
INTERNATIONAL_FEEDS = [
    ("BBC News", "https://feeds.bbci.co.uk/news/world/rss.xml"),
    ("The Guardian", "https://www.theguardian.com/world/rss"),
    ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml"),
]
INDIAN_FEEDS = [
    ("The Hindu", "https://www.thehindu.com/news/national/feeder/default.rss"),
    ("Times of India", "https://timesofindia.indiatimes.com/rssfeedstopstories.cms"),
    ("NDTV", "https://feeds.feedburner.com/ndtvnews-top-stories"),
]

# Groq is only used to write short news summaries. Tried in this order.
GROQ_MODELS = ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "llama-3.3-70b-versatile"]

# =============================================================================
# CONSTANTS
# =============================================================================

APP_DIR = Path(__file__).resolve().parent
PREVIEW_FILE = APP_DIR / "weather_preview.html"

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_AIR_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587
USER_AGENT = "WeatherNewsMailer/2.0 (+github-actions)"

REQUIRED_FOR_SENDING = ("GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "RECEIVER_EMAIL")

WMO = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Rime fog", 51: "Light drizzle", 53: "Moderate drizzle",
    55: "Dense drizzle", 56: "Light freezing drizzle", 57: "Dense freezing drizzle",
    61: "Slight rain", 63: "Moderate rain", 65: "Heavy rain",
    66: "Light freezing rain", 67: "Heavy freezing rain",
    71: "Slight snow", 73: "Moderate snow", 75: "Heavy snow", 77: "Snow grains",
    80: "Slight rain showers", 81: "Moderate rain showers", 82: "Violent rain showers",
    85: "Slight snow showers", 86: "Heavy snow showers",
    95: "Thunderstorm", 96: "Thunderstorm with slight hail", 99: "Thunderstorm with heavy hail",
}

EMOJI_RE = re.compile("[\U0001F000-\U0001FFFF\u2190-\u21FF\u2300-\u23FF"
                      "\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200d]")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

try:
    TZ = ZoneInfo(TIMEZONE) if ZoneInfo else None
except Exception:
    TZ = None


def log(message):
    print("[%s] %s" % (now().strftime("%H:%M:%S"), message), flush=True)


# =============================================================================
# SMALL HELPERS
# =============================================================================

def now():
    return datetime.now(TZ) if TZ else datetime.now().astimezone()


def clean(text):
    """Strip emojis and collapse whitespace."""
    return re.sub(r"\s+", " ", EMOJI_RE.sub("", str(text or ""))).strip()


def esc(text):
    return html.escape(clean(text))


def num(value, unit="", nd=0, default="n/a"):
    if value is None:
        return default
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return ("%.*f" % (nd, v)) + (" " + unit if unit else "")


def compass(deg):
    if deg is None:
        return ""
    names = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
             "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
    return names[int((float(deg) % 360) / 22.5 + 0.5) % 16]


def aqi_label(aqi):
    if aqi is None:
        return "n/a"
    for limit, name in ((50, "Good"), (100, "Moderate"), (150, "Unhealthy for sensitive groups"),
                        (200, "Unhealthy"), (300, "Very unhealthy")):
        if aqi <= limit:
            return name
    return "Hazardous"


def split_emails(text):
    return [p.strip() for p in re.split(r"[,;]", text or "") if p.strip()]


def valid_emails(text):
    items = split_emails(text)
    return bool(items) and all(EMAIL_RE.match(i) for i in items)


def load_dotenv():
    """Load KEY=VALUE pairs from .env (or _env). Real environment variables win,
    unless they are set but empty."""
    for name in (".env", "_env"):
        path = APP_DIR / name
        if not path.is_file():
            continue
        try:
            for raw in path.read_text(encoding="utf-8").splitlines():
                raw = raw.strip()
                if not raw or raw.startswith("#") or "=" not in raw:
                    continue
                if raw.startswith("export "):
                    raw = raw[7:]
                key, val = raw.split("=", 1)
                key, val = key.strip(), val.strip().strip('"').strip("'")
                if key and val and not os.environ.get(key):
                    os.environ[key] = val
        except OSError as exc:
            log("Warning: could not read %s: %s" % (name, exc))


def get_config():
    keys = ("NEWS_API_KEY", "GROQ_API_KEY", "GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "RECEIVER_EMAIL")
    cfg = {k: (os.environ.get(k) or "").strip() for k in keys}
    cfg["GMAIL_APP_PASSWORD"] = cfg["GMAIL_APP_PASSWORD"].replace(" ", "")
    return cfg


# =============================================================================
# HTTP
# =============================================================================

class ApiError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def http_request(url, method="GET", headers=None, payload=None, timeout=25, retries=1):
    """Returns the response body as bytes. Retries on 429 / 5xx / network errors."""
    hdrs = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    hdrs.update(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    last = None
    for attempt in range(max(1, retries)):
        try:
            req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:300]
            last = ApiError("HTTP %s from %s: %s" % (exc.code, urllib.parse.urlparse(url).netloc, body),
                            exc.code)
            if exc.code not in (429, 500, 502, 503, 504):
                raise last
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = ApiError("Network error for %s: %s" % (urllib.parse.urlparse(url).netloc, exc))
        if attempt < retries - 1:
            time.sleep(2 ** attempt)
    raise last


def http_json(url, **kwargs):
    kwargs.setdefault("headers", {})["Accept"] = "application/json"
    try:
        return json.loads(http_request(url, **kwargs).decode("utf-8"))
    except ValueError as exc:
        raise ApiError("Invalid JSON from %s: %s" % (urllib.parse.urlparse(url).netloc, exc))


# =============================================================================
# WEATHER  (Open-Meteo, no API key)
# =============================================================================

def fetch_weather():
    params = {
        "latitude": LATITUDE, "longitude": LONGITUDE, "timezone": "auto", "forecast_days": 3,
        "current": ",".join(["temperature_2m", "relative_humidity_2m", "apparent_temperature",
                             "dew_point_2m", "is_day", "precipitation", "weather_code", "cloud_cover",
                             "pressure_msl", "surface_pressure", "wind_speed_10m",
                             "wind_direction_10m", "wind_gusts_10m"]),
        "hourly": ",".join(["temperature_2m", "apparent_temperature", "relative_humidity_2m",
                            "precipitation_probability", "precipitation", "weather_code",
                            "wind_speed_10m", "wind_direction_10m", "visibility", "uv_index"]),
        "daily": ",".join(["weather_code", "temperature_2m_max", "temperature_2m_min",
                           "apparent_temperature_max", "apparent_temperature_min",
                           "precipitation_sum", "precipitation_probability_max", "precipitation_hours",
                           "uv_index_max", "sunrise", "sunset", "daylight_duration",
                           "sunshine_duration", "wind_speed_10m_max", "wind_gusts_10m_max",
                           "wind_direction_10m_dominant"]),
    }
    data = http_json(OPEN_METEO_URL + "?" + urllib.parse.urlencode(params), retries=3)
    cur, hr, dy = data["current"], data["hourly"], data["daily"]

    floor_hour = datetime.fromisoformat(cur["time"]).replace(minute=0, second=0, microsecond=0)
    start = 0
    for i, t in enumerate(hr["time"]):
        if datetime.fromisoformat(t) >= floor_hour:
            start = i
            break
    hourly = []
    for i in range(start, min(start + 12, len(hr["time"]))):
        vis = hr.get("visibility", [None] * len(hr["time"]))[i]
        hourly.append({
            "time": hr["time"][i][11:16],
            "condition": WMO.get(hr["weather_code"][i], "Unknown"),
            "temp_c": hr["temperature_2m"][i],
            "feels_like_c": hr.get("apparent_temperature", [None] * len(hr["time"]))[i],
            "humidity_pct": hr.get("relative_humidity_2m", [None] * len(hr["time"]))[i],
            "rain_chance_pct": hr["precipitation_probability"][i],
            "rain_mm": hr["precipitation"][i],
            "wind_kmh": hr["wind_speed_10m"][i],
            "wind_dir": compass(hr.get("wind_direction_10m", [None] * len(hr["time"]))[i]),
            "visibility_km": (vis / 1000.0) if vis is not None else None,
            "uv": hr["uv_index"][i],
        })

    def dval(key, idx):
        arr = dy.get(key)
        return arr[idx] if arr and idx < len(arr) else None

    daily = []
    for idx, date_str in enumerate(dy["time"]):
        try:
            day_label = "Today" if idx == 0 else ("Tomorrow" if idx == 1 else
                                                  datetime.fromisoformat(date_str).strftime("%a"))
            date_fmt = datetime.fromisoformat(date_str).strftime("%d %b")
        except ValueError:
            day_label, date_fmt = "Day %d" % (idx + 1), date_str
        sunrise = dval("sunrise", idx) or ""
        sunset = dval("sunset", idx) or ""
        daylight_s = dval("daylight_duration", idx)
        sunshine_s = dval("sunshine_duration", idx)
        daily.append({
            "label": day_label,
            "date": date_fmt,
            "condition": WMO.get(dval("weather_code", idx), "Unknown"),
            "max_c": dval("temperature_2m_max", idx),
            "min_c": dval("temperature_2m_min", idx),
            "feels_max_c": dval("apparent_temperature_max", idx),
            "feels_min_c": dval("apparent_temperature_min", idx),
            "rain_mm": dval("precipitation_sum", idx),
            "rain_chance_pct": dval("precipitation_probability_max", idx),
            "rain_hours": dval("precipitation_hours", idx),
            "uv_max": dval("uv_index_max", idx),
            "sunrise": sunrise[11:16] if len(sunrise) >= 16 else sunrise,
            "sunset": sunset[11:16] if len(sunset) >= 16 else sunset,
            "daylight_hrs": (daylight_s / 3600.0) if daylight_s is not None else None,
            "sunshine_hrs": (sunshine_s / 3600.0) if sunshine_s is not None else None,
            "wind_max_kmh": dval("wind_speed_10m_max", idx),
            "gust_max_kmh": dval("wind_gusts_10m_max", idx),
            "wind_dir": compass(dval("wind_direction_10m_dominant", idx)),
        })

    air = None
    try:
        a = http_json(OPEN_METEO_AIR_URL + "?" + urllib.parse.urlencode({
            "latitude": LATITUDE, "longitude": LONGITUDE, "timezone": "auto",
            "current": "us_aqi,european_aqi,pm2_5,pm10,ozone,nitrogen_dioxide"}), retries=2)["current"]
        air = {
            "us_aqi": a.get("us_aqi"),
            "eu_aqi": a.get("european_aqi"),
            "pm2_5": a.get("pm2_5"),
            "pm10": a.get("pm10"),
            "ozone": a.get("ozone"),
            "no2": a.get("nitrogen_dioxide"),
        }
    except (ApiError, KeyError):
        air = None

    cur_hour = hourly[0] if hourly else {}
    return {
        "location": LOCATION_NAME, "lat": LATITUDE, "lon": LONGITUDE,
        "grid_lat": data.get("latitude"), "grid_lon": data.get("longitude"),
        "elevation_m": data.get("elevation"), "timezone": data.get("timezone"),
        "observed_at": cur["time"].replace("T", " "),
        "current": {
            "condition": WMO.get(cur["weather_code"], "Unknown"),
            "is_day": bool(cur.get("is_day", 1)),
            "temp_c": cur["temperature_2m"],
            "feels_like_c": cur["apparent_temperature"],
            "dew_point_c": cur.get("dew_point_2m"),
            "humidity_pct": cur["relative_humidity_2m"],
            "cloud_pct": cur["cloud_cover"],
            "rain_mm": cur["precipitation"],
            "pressure_hpa": cur["pressure_msl"],
            "surface_pressure_hpa": cur.get("surface_pressure"),
            "wind_kmh": cur["wind_speed_10m"],
            "wind_dir": compass(cur["wind_direction_10m"]),
            "gust_kmh": cur["wind_gusts_10m"],
            "visibility_km": cur_hour.get("visibility_km"),
            "uv": cur_hour.get("uv"),
        },
        "hourly": hourly,
        "today": daily[0],
        "daily": daily,
        "air": air,
    }


def weather_summary(snap):
    c, t = snap["current"], snap["today"]
    return ("%s, %s C now (feels like %s C). Today: high %s C, low %s C, rain chance up to %s." % (
        c["condition"], num(c["temp_c"], nd=1), num(c["feels_like_c"], nd=1),
        num(t["max_c"], nd=1), num(t["min_c"], nd=1), num(t["rain_chance_pct"], "%")))


# =============================================================================
# NEWS  (public RSS feeds, optional Groq summaries)
# =============================================================================

def short_text(text, limit=300):
    text = clean(re.sub(r"<[^>]+>", " ", html.unescape(text or "")))
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(",;:") + "..."


def fetch_rss(source, url):
    raw = http_request(url, headers={"Accept": "application/rss+xml, application/xml, text/xml"},
                       timeout=20, retries=2)
    root = ET.fromstring(raw)
    items = []
    for node in root.iter("item"):
        title = clean(node.findtext("title"))
        link = (node.findtext("link") or "").strip()
        if not title or not link.startswith(("http://", "https://")):
            continue
        published = ""
        try:
            published = parsedate_to_datetime(node.findtext("pubDate")).strftime("%d %b %Y")
        except (TypeError, ValueError):
            pass
        items.append({"title": title, "link": link, "source": source, "published": published,
                      "description": short_text(node.findtext("description")), "summary": ""})
    return items


def top_news(feeds, count=NEWS_PER_SECTION):
    """Walk the feed list until `count` unique headlines are collected."""
    picked, seen, errors = [], set(), []
    for source, url in feeds:
        try:
            for item in fetch_rss(source, url):
                key = item["title"].lower()
                if key not in seen:
                    seen.add(key)
                    picked.append(item)
                if len(picked) >= count:
                    return picked, errors
        except (ApiError, ET.ParseError) as exc:
            errors.append("%s: %s" % (source, str(exc)[:100]))
            log("  feed failed - %s: %s" % (source, str(exc)[:100]))
    return picked, errors


def groq_summarise(api_key, items):
    """Adds a 1-2 sentence neutral summary to each item. Falls back silently to the
    feed's own description if Groq is unavailable."""
    if not api_key or not items:
        return
    listing = "\n".join("%d. HEADLINE: %s | DETAIL: %s" % (i + 1, it["title"], it["description"] or "n/a")
                        for i, it in enumerate(items))
    messages = [
        {"role": "system", "content": (
            "You write neutral news digests. For each numbered story write ONE or TWO plain "
            "sentences (max 40 words) using ONLY the headline and detail supplied; do not add "
            "facts, opinions or emojis. Reply with a single JSON object: "
            '{"summaries": ["...", "..."]} with exactly one string per story, in order.')},
        {"role": "user", "content": listing},
    ]
    for model in GROQ_MODELS:
        payload = {"model": model, "messages": messages, "temperature": 0.2,
                   "max_completion_tokens": 1500, "response_format": {"type": "json_object"}}
        if model.startswith("openai/gpt-oss"):
            payload["reasoning_effort"] = "low"
        try:
            try:
                out = http_json(GROQ_URL, method="POST", headers={"Authorization": "Bearer " + api_key},
                                payload=payload, timeout=60)
            except ApiError as exc:
                if exc.status != 400:
                    raise
                payload.pop("response_format")       # model rejects JSON mode: retry plain
                out = http_json(GROQ_URL, method="POST", headers={"Authorization": "Bearer " + api_key},
                                payload=payload, timeout=60)
            text = (out["choices"][0]["message"].get("content") or "").strip()
            text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
            summaries = json.loads(text[text.find("{"): text.rfind("}") + 1])["summaries"]
            if len(summaries) != len(items):
                raise ValueError("summary count mismatch")
            for it, s in zip(items, summaries):
                it["summary"] = clean(s)
            log("  news summaries written by %s" % model)
            return
        except (ApiError, ValueError, KeyError, TypeError) as exc:
            log("  Groq model %s failed (%s)" % (model, str(exc)[:80]))
    log("  Groq unavailable, using feed descriptions instead")


def fetch_newsapi(api_key, params, count=NEWS_PER_SECTION):
    """Top headlines from NewsAPI. The key is sent in a header, never in the URL."""
    query = dict(params, pageSize=count * 4)
    data = http_json(NEWSAPI_URL + "?" + urllib.parse.urlencode(query),
                     headers={"X-Api-Key": api_key}, retries=2)
    if data.get("status") != "ok":
        raise ApiError("NewsAPI error: %s" % data.get("message", data.get("code", "unknown")))
    items, seen = [], set()
    for art in data.get("articles", []):
        title = clean(art.get("title"))
        link = (art.get("url") or "").strip()
        if (not title or "[Removed]" in title or not link.startswith(("http://", "https://"))
                or title.lower() in seen):
            continue
        seen.add(title.lower())
        source = clean((art.get("source") or {}).get("name")) or "NewsAPI"
        if title.endswith(" - " + source):          # NewsAPI appends the publisher to titles
            title = title[: -len(source) - 3].rstrip()
        published = ""
        try:
            published = datetime.fromisoformat(art["publishedAt"].replace("Z", "+00:00")) \
                .astimezone(TZ).strftime("%d %b %Y") if TZ else art["publishedAt"][:10]
        except (KeyError, ValueError, TypeError, AttributeError):
            pass
        desc = short_text(art.get("description"))
        items.append({"title": title, "link": link,
                      "source": source,
                      "published": published, "description": "" if "[Removed]" in desc else desc,
                      "summary": ""})
        if len(items) >= count:
            break
    return items


def fetch_news(news_key, groq_key):
    sections = (
        ("international", {"sources": NEWSAPI_INTERNATIONAL_SOURCES}, INTERNATIONAL_FEEDS),
        ("india", {"country": NEWSAPI_INDIA_COUNTRY}, INDIAN_FEEDS),
    )
    news = {}
    for label, api_params, feeds in sections:
        items = []
        if news_key:
            try:
                items = fetch_newsapi(news_key, api_params)
                log("  %s news: %d item(s) from NewsAPI" % (label, len(items)))
            except ApiError as exc:
                log("  NewsAPI failed for %s: %s" % (label, str(exc)[:120]))
        else:
            log("  NEWS_API_KEY not set")
        if len(items) < NEWS_PER_SECTION:
            log("  using RSS backup for %s news" % label)
            backup, _ = top_news(feeds, NEWS_PER_SECTION - len(items))
            items += [b for b in backup if b["title"].lower() not in {i["title"].lower() for i in items}]
            log("  %s news: %d item(s) total" % (label, len(items)))
        news[label] = items[:NEWS_PER_SECTION]
    groq_summarise(groq_key, news["international"] + news["india"])
    return news


# =============================================================================
# E-MAIL TEMPLATE  (tables only, clean light theme, no emojis)
# =============================================================================

C_BG = "#f4f6f8"
C_CARD = "#ffffff"
C_NAVY = "#1e293b"
C_ACCENT = "#2563eb"
C_TEXT = "#1e293b"
C_SUBTEXT = "#475569"
C_MUTED = "#64748b"
C_BORDER = "#e2e8f0"
C_SOFT = "#f8fafc"
C_ALT = "#fbfcfd"


def uv_label(uv):
    if uv is None:
        return "n/a"
    v = float(uv)
    if v < 3:
        return "Low"
    if v < 6:
        return "Moderate"
    if v < 8:
        return "High"
    if v < 11:
        return "Very high"
    return "Extreme"


def aqi_colors(aqi):
    if aqi is None:
        return "#f1f5f9", "#475569"
    v = float(aqi)
    if v <= 50:
        return "#dcfce7", "#166534"
    if v <= 100:
        return "#fef9c3", "#854d0e"
    if v <= 150:
        return "#ffedd5", "#9a3412"
    return "#fee2e2", "#991b1b"


def build_advisories(snap):
    """Derive concise, practical daily takeaways directly from the forecast."""
    c, t, air = snap["current"], snap["today"], snap["air"]
    tips = []

    rain_pct = float(t.get("rain_chance_pct") or 0)
    rain_mm = float(t.get("rain_mm") or 0)
    if rain_pct >= 60 or rain_mm >= 5:
        tips.append(("Rain", "Carry an umbrella — %s chance (%s total)." % (
            num(rain_pct, "%"), num(rain_mm, "mm", 1))))
    elif rain_pct >= 25 or rain_mm >= 0.5:
        tips.append(("Rain", "Light/isolated rain possible (%s chance, %s)." % (
            num(rain_pct, "%"), num(rain_mm, "mm", 1))))
    else:
        tips.append(("Rain", "Dry conditions expected (%s chance, %s)." % (
            num(rain_pct, "%"), num(rain_mm, "mm", 1))))

    uv_max = t.get("uv_max")
    if uv_max is not None:
        u = float(uv_max)
        if u >= 6:
            tips.append(("Sun & UV", "Peak UV %s (%s) — use sun protection between 10:00 and 16:00." % (
                num(u, nd=1), uv_label(u))))
        elif u >= 3:
            tips.append(("Sun & UV", "Peak UV %s (%s) — sunglasses or light shade around midday." % (
                num(u, nd=1), uv_label(u))))
        else:
            tips.append(("Sun & UV", "Low UV today (peak %s)." % num(u, nd=1)))

    feels = c.get("feels_like_c")
    hum = c.get("humidity_pct")
    if feels is not None:
        f = float(feels)
        if f >= 35:
            note = "Hot — stay hydrated and avoid heavy midday sun"
        elif f >= 29:
            note = "Warm" + (" and humid" if (hum or 0) >= 65 else "")
        elif f >= 20:
            note = "Comfortable" + (" and humid" if (hum or 0) >= 75 else "")
        else:
            note = "Cool — a light layer may help"
        tips.append(("Comfort", "%s (feels like %s, dew point %s)." % (
            note, num(feels, "C", 1), num(c.get("dew_point_c"), "C", 1))))

    if air and air.get("us_aqi") is not None:
        aqi = air["us_aqi"]
        if aqi <= 50:
            aq_note = "Clean air for outdoor activity."
        elif aqi <= 100:
            aq_note = "Acceptable; sensitive individuals should pace prolonged outdoor exertion."
        else:
            aq_note = "Consider limiting prolonged outdoor exertion."
        tips.append(("Air", "US AQI %s (%s). %s" % (num(aqi), aqi_label(aqi), aq_note)))

    return tips


def h_section(title, body_html, subtitle=None):
    sub = ('<span style="font-weight:normal;text-transform:none;letter-spacing:0;'
           'color:%s;font-size:11px;margin-left:8px;">%s</span>' % (C_MUTED, esc(subtitle))) if subtitle else ""
    return (
        '<table role="presentation" width="100%%" cellpadding="0" cellspacing="0" '
        'style="border-collapse:collapse;margin-top:20px;border:1px solid %s;border-radius:6px;">'
        '<tr><td style="padding:10px 14px;background:%s;border-bottom:1px solid %s;'
        'font-size:11px;font-weight:bold;letter-spacing:0.8px;text-transform:uppercase;color:%s;">'
        '%s%s</td></tr>'
        '<tr><td style="padding:0;background:%s;">%s</td></tr></table>'
    ) % (C_BORDER, C_SOFT, C_BORDER, C_NAVY, esc(title), sub, C_CARD, body_html)


def h_kv_pairs(rows):
    """Render key-value rows inside a clean inner table (2 columns per row, or 4 on paired rows)."""
    trs = []
    for idx, (label, value) in enumerate(rows):
        bg = C_CARD if idx % 2 == 0 else C_ALT
        border = "border-bottom:1px solid %s;" % C_BORDER if idx < len(rows) - 1 else ""
        trs.append(
            '<tr style="background:%s;">'
            '<td style="padding:8px 14px;%swidth:36%%;font-size:12px;font-weight:bold;color:%s;vertical-align:top;">%s</td>'
            '<td style="padding:8px 14px;%sfont-size:13px;color:%s;vertical-align:top;">%s</td>'
            '</tr>' % (bg, border, C_SUBTEXT, esc(label), border, C_TEXT, value)
        )
    return '<table role="presentation" width="100%%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;">%s</table>' % "".join(trs)


def h_grid(headers, rows, align_right_from=None):
    head_cells = []
    for i, h in enumerate(headers):
        al = "right" if (align_right_from is not None and i >= align_right_from) else "left"
        head_cells.append(
            '<td align="%s" style="padding:8px 10px;background:%s;border-bottom:1px solid %s;'
            'font-size:11px;font-weight:bold;color:%s;white-space:nowrap;">%s</td>'
            % (al, C_SOFT, C_BORDER, C_SUBTEXT, esc(h))
        )
    body_rows = []
    for r_idx, r in enumerate(rows):
        bg = C_CARD if r_idx % 2 == 0 else C_ALT
        border = "border-bottom:1px solid %s;" % C_BORDER if r_idx < len(rows) - 1 else ""
        cells = []
        for i, c in enumerate(r):
            al = "right" if (align_right_from is not None and i >= align_right_from) else "left"
            fw = "font-weight:bold;" if i == 0 else ""
            ws = "" if i == 1 else "white-space:nowrap;"
            cells.append(
                '<td align="%s" style="padding:8px 10px;%sfont-size:12px;color:%s;%s%s">%s</td>'
                % (al, border, C_TEXT, fw, ws, esc(c))
            )
        body_rows.append('<tr style="background:%s;">%s</tr>' % (bg, "".join(cells)))
    return (
        '<div style="overflow-x:auto;"><table role="presentation" width="100%%" cellpadding="0" cellspacing="0" '
        'style="border-collapse:collapse;"><tr>%s</tr>%s</table></div>'
    ) % ("".join(head_cells), "".join(body_rows))


def h_news(items):
    if not items:
        return '<div style="padding:14px;font-size:13px;color:%s;">News is unavailable right now.</div>' % C_MUTED
    trs = []
    for idx, it in enumerate(items):
        body = it["summary"] or it["description"]
        meta = "  |  ".join(p for p in (it["source"], it["published"]) if p)
        border = "border-bottom:1px solid %s;" % C_BORDER if idx < len(items) - 1 else ""
        link_escaped = html.escape(it["link"], quote=True)
        trs.append(
            '<tr><td style="padding:12px 14px;%s">'
            '<div style="font-size:14px;font-weight:bold;line-height:1.4;">'
            '<a href="%s" style="color:%s;text-decoration:none;">%s</a></div>'
            '%s'
            '<div style="margin-top:6px;font-size:11px;color:%s;">%s'
            ' &nbsp;&middot;&nbsp; <a href="%s" style="color:%s;text-decoration:underline;">Read article</a>'
            '</div></td></tr>' % (
                border, link_escaped, C_NAVY, esc(it["title"]),
                ('<div style="margin-top:5px;font-size:13px;line-height:1.5;color:%s;">%s</div>'
                 % (C_SUBTEXT, esc(body))) if body else "",
                C_MUTED, esc(meta), link_escaped, C_ACCENT
            )
        )
    return '<table role="presentation" width="100%%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;">%s</table>' % "".join(trs)


def render_email(snap, news, generated):
    cur, today, air = snap["current"], snap["today"], snap["air"]
    advisories = build_advisories(snap)

    aqi_val = air["us_aqi"] if air else None
    aqi_bg, aqi_fg = aqi_colors(aqi_val)
    aqi_pill = ('<span style="display:inline-block;padding:2px 8px;border-radius:10px;'
                'background:%s;color:%s;font-size:11px;font-weight:bold;">%s</span>'
                % (aqi_bg, aqi_fg, esc("AQI %s (%s)" % (num(aqi_val), aqi_label(aqi_val))))) if air else "n/a"

    hero_html = (
        '<table role="presentation" width="100%%" cellpadding="0" cellspacing="0" '
        'style="border-collapse:collapse;margin-top:16px;border:1px solid %s;border-radius:6px;background:%s;">'
        '<tr><td style="padding:16px 18px;border-bottom:1px solid %s;">'
        '<table role="presentation" width="100%%" cellpadding="0" cellspacing="0"><tr>'
        '<td style="vertical-align:middle;">'
        '<div style="font-size:32px;font-weight:bold;line-height:1.1;color:%s;">%s</div>'
        '<div style="font-size:14px;font-weight:bold;color:%s;margin-top:4px;">%s</div>'
        '</td>'
        '<td align="right" style="vertical-align:middle;font-size:12px;line-height:1.6;color:%s;">'
        'Feels like <b style="color:%s;">%s</b><br>'
        'High <b style="color:%s;">%s</b> &nbsp;/&nbsp; Low <b style="color:%s;">%s</b><br>'
        'Sunrise <b style="color:%s;">%s</b> &nbsp;/&nbsp; Sunset <b style="color:%s;">%s</b>'
        '</td></tr></table></td></tr>'
        '<tr><td style="padding:0;">'
        '<table role="presentation" width="100%%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;"><tr>'
        '<td width="25%%" style="padding:10px 12px;border-right:1px solid %s;vertical-align:top;">'
        '<div style="font-size:10px;text-transform:uppercase;letter-spacing:0.6px;color:%s;">Humidity</div>'
        '<div style="font-size:14px;font-weight:bold;color:%s;margin-top:2px;">%s</div>'
        '<div style="font-size:11px;color:%s;">Dew pt %s</div></td>'
        '<td width="25%%" style="padding:10px 12px;border-right:1px solid %s;vertical-align:top;">'
        '<div style="font-size:10px;text-transform:uppercase;letter-spacing:0.6px;color:%s;">Wind</div>'
        '<div style="font-size:14px;font-weight:bold;color:%s;margin-top:2px;">%s %s</div>'
        '<div style="font-size:11px;color:%s;">Gusts %s</div></td>'
        '<td width="25%%" style="padding:10px 12px;border-right:1px solid %s;vertical-align:top;">'
        '<div style="font-size:10px;text-transform:uppercase;letter-spacing:0.6px;color:%s;">Rain Today</div>'
        '<div style="font-size:14px;font-weight:bold;color:%s;margin-top:2px;">%s</div>'
        '<div style="font-size:11px;color:%s;">Total %s</div></td>'
        '<td width="25%%" style="padding:10px 12px;vertical-align:top;">'
        '<div style="font-size:10px;text-transform:uppercase;letter-spacing:0.6px;color:%s;">Air Quality</div>'
        '<div style="margin-top:3px;">%s</div>'
        '<div style="font-size:11px;color:%s;margin-top:2px;">PM2.5 %s</div></td>'
        '</tr></table></td></tr></table>'
    ) % (
        C_BORDER, C_SOFT, C_BORDER,
        C_NAVY, esc(num(cur["temp_c"], "C", 1)), C_ACCENT, esc(cur["condition"]),
        C_SUBTEXT, C_TEXT, esc(num(cur["feels_like_c"], "C", 1)),
        C_TEXT, esc(num(today["max_c"], "C", 1)), C_TEXT, esc(num(today["min_c"], "C", 1)),
        C_TEXT, esc(today["sunrise"]), C_TEXT, esc(today["sunset"]),
        C_BORDER, C_MUTED, C_TEXT, esc(num(cur["humidity_pct"], "%")), C_MUTED, esc(num(cur.get("dew_point_c"), "C", 1)),
        C_BORDER, C_MUTED, C_TEXT, esc(num(cur["wind_kmh"], "km/h")), esc(cur["wind_dir"]), C_MUTED, esc(num(cur["gust_kmh"], "km/h")),
        C_BORDER, C_MUTED, C_TEXT, esc(num(today["rain_chance_pct"], "%")), C_MUTED, esc(num(today["rain_mm"], "mm", 1)),
        C_MUTED, aqi_pill, C_MUTED, esc(num(air["pm2_5"], "ug/m3", 1) if air else "n/a"),
    )

    adv_rows = [(k, esc(v)) for k, v in advisories]

    now_rows = [
        ("Temperature / Feels like", esc("%s (feels like %s)" % (num(cur["temp_c"], "C", 1), num(cur["feels_like_c"], "C", 1)))),
        ("Dew point / Humidity", esc("%s  |  %s relative humidity" % (num(cur.get("dew_point_c"), "C", 1), num(cur["humidity_pct"], "%")))),
        ("Cloud cover / Precipitation", esc("%s cloud cover  |  %s rain now" % (num(cur["cloud_pct"], "%"), num(cur["rain_mm"], "mm", 1)))),
        ("Wind & Gusts", esc("%s %s, gusts up to %s" % (num(cur["wind_kmh"], "km/h"), cur["wind_dir"], num(cur["gust_kmh"], "km/h")))),
        ("Visibility / Current UV", esc("%s  |  UV %s (%s)" % (num(cur.get("visibility_km"), "km", 1), num(cur.get("uv"), nd=1), uv_label(cur.get("uv"))))),
        ("Pressure (MSL / Surface)", esc("%s  |  %s" % (num(cur["pressure_hpa"], "hPa"), num(cur.get("surface_pressure_hpa"), "hPa")))),
    ]
    if air:
        now_rows.append(("Air quality index", "%s &nbsp;|&nbsp; EU AQI %s" % (aqi_pill, esc(num(air.get("eu_aqi"))))))
        now_rows.append(("Particulates & Gases", esc("PM2.5 %s  |  PM10 %s  |  O3 %s  |  NO2 %s" % (
            num(air.get("pm2_5"), "ug/m3", 1), num(air.get("pm10"), "ug/m3", 1),
            num(air.get("ozone"), "ug/m3", 1), num(air.get("no2"), "ug/m3", 1)))))

    daily_rows = []
    for d in snap["daily"]:
        sun_info = "%s-%s" % (d["sunrise"], d["sunset"])
        if d.get("sunshine_hrs") is not None:
            sun_info += " (%s h sun)" % num(d["sunshine_hrs"], nd=1)
        rain_info = "%s (%s)" % (num(d["rain_chance_pct"], "%"), num(d["rain_mm"], "mm", 1))
        if d.get("rain_hours"):
            rain_info += " · %sh" % num(d["rain_hours"], nd=0)
        daily_rows.append([
            "%s (%s)" % (d["label"], d["date"]),
            d["condition"],
            "%s / %s" % (num(d["max_c"], "°C", 0), num(d["min_c"], "°C", 0)),
            rain_info,
            "%s %s (g %s)" % (num(d["wind_max_kmh"], "km/h"), d["wind_dir"], num(d["gust_max_kmh"], nd=0)),
            "%s (%s)" % (num(d["uv_max"], nd=1), uv_label(d["uv_max"])),
            sun_info,
        ])

    hourly = [[
        h["time"],
        h["condition"],
        "%s (%s)" % (num(h["temp_c"], "C", 1), num(h.get("feels_like_c"), "C", 0)),
        "%s / %s" % (num(h["rain_chance_pct"], "%"), num(h["rain_mm"], "mm", 1)),
        num(h.get("humidity_pct"), "%"),
        "%s %s" % (num(h["wind_kmh"], "km/h"), h.get("wind_dir", "")),
        "%s / UV %s" % (num(h["visibility_km"], "km", 1), num(h["uv"], nd=0)),
    ] for h in snap["hourly"]]

    daytime_label = "Daytime" if cur.get("is_day", True) else "Nighttime"
    page = (
        '<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" '
        'content="width=device-width, initial-scale=1"><title>Daily Weather and News</title></head>'
        '<body style="margin:0;padding:0;background:%s;font-family:Arial,Helvetica,sans-serif;color:%s;">'
        '<table role="presentation" width="100%%" cellpadding="0" cellspacing="0" style="background:%s;">'
        '<tr><td align="center" style="padding:20px 10px;">'
        '<table role="presentation" cellpadding="0" cellspacing="0" '
        'style="width:680px;max-width:100%%;border-collapse:collapse;background:%s;border:1px solid %s;border-radius:8px;">'
        '<tr><td style="padding:20px 22px 16px;background:%s;border-radius:8px 8px 0 0;">'
        '<div style="font-size:20px;font-weight:bold;color:#ffffff;letter-spacing:0.2px;">Daily Weather &amp; News</div>'
        '<div style="font-size:12px;color:#cbd5e1;margin-top:4px;">%s &nbsp;&middot;&nbsp; Observed %s (%s) &nbsp;&middot;&nbsp; %s</div>'
        '</td></tr>'
        '<tr><td style="padding:4px 20px 22px;">'
        '%s%s%s%s%s%s%s'
        '<div style="font-size:11px;color:%s;margin-top:20px;border-top:1px solid %s;padding-top:12px;line-height:1.55;">'
        'Location: %.4f, %.4f (model grid %.4f, %.4f, elevation %s).<br>'
        'Sources: Open-Meteo (Weather &amp; Air Quality) &middot; NewsAPI.org / RSS &middot; Generated %s.'
        '</div></td></tr></table></td></tr></table></body></html>'
    ) % (
        C_BG, C_TEXT, C_BG,
        C_CARD, C_BORDER,
        C_NAVY, esc(snap["location"]), esc(snap["observed_at"]), esc(snap["timezone"]), daytime_label,
        hero_html,
        h_section("Today's takeaways", h_kv_pairs(adv_rows)),
        h_section("Current conditions & air quality", h_kv_pairs(now_rows)),
        h_section("3-day forecast", h_grid(["Day", "Condition", "High / Low", "Rain", "Max wind", "Peak UV", "Sunrise / Sunset"], daily_rows)),
        h_section("Next 12 hours", h_grid(["Time", "Condition", "Temp (feels)", "Rain", "Humidity", "Wind", "Vis / UV"], hourly),
                  subtitle="Hourly local breakdown"),
        h_section("International news", h_news(news["international"]), subtitle="Top %d headlines" % NEWS_PER_SECTION),
        h_section("Indian news", h_news(news["india"]), subtitle="Top %d headlines" % NEWS_PER_SECTION),
        C_MUTED, C_BORDER,
        snap["lat"], snap["lon"], snap["grid_lat"] or 0, snap["grid_lon"] or 0,
        esc(num(snap["elevation_m"], "m")), esc(generated),
    )

    t = ["DAILY WEATHER & NEWS", "%s | Observed %s (%s)" % (snap["location"], snap["observed_at"], daytime_label), "",
         weather_summary(snap), "", "TODAY'S TAKEAWAYS"]
    t += ["- %s: %s" % (k, v) for k, v in advisories]
    t += ["", "CURRENT CONDITIONS & AIR QUALITY"]
    t += ["%s: %s" % (k, html.unescape(re.sub("<[^>]+>", "", v))) for k, v in now_rows]
    t += ["", "3-DAY FORECAST", "Day | Condition | High / Low | Rain | Max wind | Peak UV | Sun"]
    t += [" | ".join(r) for r in daily_rows]
    t += ["", "NEXT 12 HOURS", "Time | Condition | Temp (feels) | Rain | Humidity | Wind | Vis / UV"]
    t += [" | ".join(r) for r in hourly]
    for title, key in (("INTERNATIONAL NEWS", "international"), ("INDIAN NEWS", "india")):
        t += ["", title]
        if not news[key]:
            t.append("News is unavailable right now.")
        for n, it in enumerate(news[key], 1):
            t += ["%d. %s (%s | %s)" % (n, it["title"], it["source"], it["published"] or "n/a"),
                  "   " + (it["summary"] or it["description"]), "   " + it["link"]]
    t += ["", "Weather & Air: Open-Meteo. News: NewsAPI.org / RSS. Generated %s." % generated]
    return page, "\n".join(t)


# =============================================================================
# MAIL TRANSPORT  (Gmail SMTP)
# =============================================================================

def make_message(sender, receivers, subject, text, html_body):
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = ", ".join(receivers)
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1])
    msg.set_content(text)
    msg.add_alternative(html_body, subtype="html")
    return msg


def send_mail(user, password, msg):
    last = None
    for attempt in range(3):
        try:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as server:
                server.ehlo()
                server.starttls(context=ssl.create_default_context())
                server.ehlo()
                server.login(user, password)
                server.send_message(msg)
            return
        except smtplib.SMTPAuthenticationError:
            raise RuntimeError(
                "Gmail rejected the login. Use a 16 character App Password "
                "(Google Account > Security > 2-Step Verification > App passwords), "
                "not your normal password.")
        except (smtplib.SMTPException, OSError) as exc:
            last = exc
            log("  SMTP attempt %d failed: %s" % (attempt + 1, exc))
            time.sleep(2 * (attempt + 1))
    raise RuntimeError("Could not send the mail: %s" % last)


# =============================================================================
# MAIN
# =============================================================================

def main():
    parser = argparse.ArgumentParser(description="Send the daily weather and news e-mail.")
    parser.add_argument("--dry-run", action="store_true",
                        help="build weather_preview.html and do not send anything")
    args = parser.parse_args()

    load_dotenv()
    cfg = get_config()

    if not args.dry_run:
        missing = [k for k in REQUIRED_FOR_SENDING if not cfg[k]]
        if missing:
            log("ERROR: missing configuration: %s" % ", ".join(missing))
            log("Set them as GitHub repository secrets, or in the local .env file.")
            return 2
        if not valid_emails(cfg["RECEIVER_EMAIL"]):
            log("ERROR: RECEIVER_EMAIL is not a valid address list: %s" % cfg["RECEIVER_EMAIL"])
            return 2
        if not EMAIL_RE.match(cfg["GMAIL_ADDRESS"]):
            log("ERROR: GMAIL_ADDRESS is not a valid e-mail address.")
            return 2
    if not cfg["NEWS_API_KEY"]:
        log("Note: NEWS_API_KEY not set - the RSS backup feeds will be used for news.")
    if not cfg["GROQ_API_KEY"]:
        log("Note: GROQ_API_KEY not set - news will use the feed descriptions instead of AI summaries.")

    log("Location: %s (%.4f, %.4f)" % (LOCATION_NAME, LATITUDE, LONGITUDE))
    try:
        log("[1/3] Fetching weather ...")
        snap = fetch_weather()
        log("      %s" % weather_summary(snap))
        log("[2/3] Fetching news ...")
        news = fetch_news(cfg["NEWS_API_KEY"], cfg["GROQ_API_KEY"])
        log("[3/3] Building e-mail ...")
        generated = now().strftime("%Y-%m-%d %H:%M:%S %Z").strip()
        html_body, text_body = render_email(snap, news, generated)
    except (ApiError, KeyError, ValueError) as exc:
        log("ERROR: could not build the report: %s" % exc)
        return 1

    if args.dry_run:
        PREVIEW_FILE.write_text(html_body, encoding="utf-8")
        log("Dry run complete. Preview saved to %s" % PREVIEW_FILE)
        return 0

    receivers = split_emails(cfg["RECEIVER_EMAIL"])
    subject = "Daily Weather and News - %s - %s" % (LOCATION_NAME.split(",")[0],
                                                    now().strftime("%d %b %Y %H:%M"))
    msg = make_message(cfg["GMAIL_ADDRESS"], receivers, subject, text_body, html_body)
    try:
        log("Sending to %d recipient(s) ..." % len(receivers))
        send_mail(cfg["GMAIL_ADDRESS"], cfg["GMAIL_APP_PASSWORD"], msg)
    except RuntimeError as exc:
        log("ERROR: %s" % exc)
        return 1
    log("Mail sent successfully.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
