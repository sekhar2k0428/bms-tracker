"""
Fast BookMyShow Ticket & Seat-Layout Tracker (HTTP/2 + Deduplicated Scans)
"""

import base64
import hashlib
import json
import os
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from curl_cffi import CurlHttpVersion
from curl_cffi import requests as cf
from notify import send_email, send_telegram

WATCHES_FILE = os.getenv("WATCHES_FILE", "watches.json")
STATE_FILE = os.getenv("STATE_FILE", "bms_state.json")
PROXY_URL = os.getenv("PROXY_URL") or os.getenv("HTTPS_PROXY") or None

BMS_BASE = "https://in.bookmyshow.com"
BMS_SEAT_ENDPOINT = "https://services-in.bookmyshow.com/doTrans.aspx"
BMS_SEAT_KEY = os.getenv("BMS_SEAT_KEY", "kYp3s6v9y$B&E)H+MbQeThWmZq4t7w!z").encode("utf-8")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASS = os.getenv("SMTP_PASS", "")
EMAIL_TO = os.getenv("EMAIL_TO", "")

IST = timezone(timedelta(hours=5, minutes=30))
TIME_WINDOWS = {
    "morning": (600, 1200),
    "afternoon": (1200, 1600),
    "evening": (1600, 1900),
    "night": (1900, 2400),
}

_PROXIES = {"http": PROXY_URL, "https": PROXY_URL} if PROXY_URL else None
_SESSION = cf.Session(
    impersonate="safari180",
    http_version=CurlHttpVersion.V2_0,
    proxies=_PROXIES,
    timeout=8,
)
_PAGE_CACHE: dict[str, str] = {}


def parse_bms_url(url: str) -> tuple[str | None, str, str]:
    parts = [p for p in urlparse(url).path.strip("/").split("/") if p]
    event_code = next((p for p in parts if re.match(r"^ET\d{6,}$", p, re.I)), None)
    date_code = next((p for p in parts if re.match(r"^\d{8}$", p)), "")
    region_slug = "hyderabad"
    if "movies" in parts:
        idx = parts.index("movies")
        if idx + 1 < len(parts) and not parts[idx + 1].upper().startswith("ET"):
            region_slug = parts[idx + 1].lower()
    return event_code, region_slug, date_code


def movie_slug_from_url(url: str) -> str:
    parts = [p for p in urlparse(url).path.strip("/").split("/") if p]
    for i, seg in enumerate(parts):
        if seg.upper().startswith("ET") and seg[2:].isdigit() and i > 0 and parts[i - 1] != "movies":
            return parts[i - 1]
    return "movie"


def fetch_html(url: str) -> str:
    if url in _PAGE_CACHE:
        return _PAGE_CACHE[url]
    for attempt in range(2):
        try:
            resp = _SESSION.get(
                url,
                headers={
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-IN,en;q=0.9",
                },
            )
            if resp.status_code in (403, 429):
                time.sleep(0.6)
                continue
            resp.raise_for_status()
            _PAGE_CACHE[url] = resp.text
            return resp.text
        except Exception:
            if attempt == 0:
                time.sleep(0.4)
    return ""


def extract_initial_state(html: str) -> dict:
    if not html:
        return {}
    match = re.search(r"window\.__INITIAL_STATE__\s*=\s*", html)
    if not match:
        return {}
    try:
        payload, _ = json.JSONDecoder().raw_decode(html[match.end():])
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def discover_event_refs(region_slug: str, movie_slug: str, base_event_code: str) -> list[dict]:
    refs: list[dict] = []
    seen: set[str] = set()
    url = f"{BMS_BASE}/movies/{region_slug}/{movie_slug}/{base_event_code}"
    state = extract_initial_state(fetch_html(url))
    queries = (state.get("synopsisMoviesApi") or {}).get("queries") or {}

    def walk(node):
        if isinstance(node, dict):
            code = str(node.get("eventCode") or "")
            if code.startswith("ET") and ("dimension" in node or "language" in node) and code not in seen:
                seen.add(code)
                refs.append({
                    "code": code,
                    "language": str(node.get("language") or "").strip(),
                    "dimension": str(node.get("dimension") or "").strip(),
                })
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(queries)
    if base_event_code not in seen:
        refs.insert(0, {"code": base_event_code, "language": "", "dimension": ""})
    return refs


def collect_open_date_codes(state: dict) -> set[str]:
    dates: set[str] = set()
    old_dates = ((state.get("showtimesByEvent") or {}).get("showDates")) or {}
    if isinstance(old_dates, dict):
        for k in old_dates:
            if re.fullmatch(r"\d{8}", str(k)):
                dates.add(str(k))

    def walk_sticky(node):
        if isinstance(node, dict):
            extra = node.get("additionalData") or {}
            if isinstance(extra, dict):
                dc = str(extra.get("dateCode") or "")
                style = str(extra.get("style") or node.get("style") or "")
                if re.fullmatch(r"\d{8}", dc) and "disabled" not in style.lower():
                    dates.add(dc)
            for v in node.values():
                walk_sticky(v)
        elif isinstance(node, list):
            for item in node:
                walk_sticky(item)

    queries = (state.get("showtimesFunctionalApi") or {}).get("queries") or {}
    for q in queries.values():
        data = (q.get("data") or {}).get("data")
        if isinstance(data, dict):
            walk_sticky(data.get("topStickyWidgets"))
    return dates


def iter_venue_cards(node):
    if isinstance(node, dict):
        if node.get("type") == "venue-card":
            yield node
            return
        for v in node.values():
            yield from iter_venue_cards(v)
    elif isinstance(node, list):
        for item in node:
            yield from iter_venue_cards(item)


def extract_shows_for_date(
    state: dict,
    target_date: str,
    region_slug: str,
    movie_slug: str,
    event_code: str,
    format_hint: str,
    language_hint: str,
) -> list[dict]:
    shows: list[dict] = []
    seen: set[str] = set()

    def parse_cards(widgets, static_venues: dict):
        for card in iter_venue_cards(widgets):
            cdata = card.get("additionalData") or {}
            venue_code = str(cdata.get("venueCode") or cdata.get("venue_code") or "")
            venue = static_venues.get(venue_code) or {}
            venue_name = str(
                cdata.get("venueName")
                or cdata.get("venue_name")
                or venue.get("venueName")
                or venue.get("VenueName")
                or f"Venue {venue_code}"
            ).strip()
            show_seat_no = str(venue.get("showSeatNo") or venue.get("ShowSeatNo") or "Y")

            raw_shows = []
            if isinstance(card.get("showtimes"), list):
                raw_shows.extend(card["showtimes"])
            for sec in card.get("showtimesSections") or []:
                if isinstance(sec, dict) and isinstance(sec.get("showtimes"), list):
                    raw_shows.extend(sec["showtimes"])

            for rs in raw_shows:
                data = rs.get("additionalData") or {}
                session_id = str(data.get("sessionId") or "")
                show_date = str(data.get("showDateCode") or "").strip()
                if not session_id or show_date != target_date:
                    continue

                dedup_key = f"{venue_code}:{session_id}:{show_date}"
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)

                widgets_bs = (
                    ((rs.get("customGestureCTA") or {}).get("additionalData") or {})
                    .get("bottomSheetData", {})
                    .get("widgets", [])
                )
                fmt_val = ""
                for w in widgets_bs:
                    vdata = w.get("variableData") or {}
                    if vdata.get("format"):
                        fmt_val = str(vdata["format"]).strip()
                        break
                if not fmt_val:
                    fmt_val = str(
                        data.get("attributes")
                        or rs.get("screenAttr")
                        or rs.get("attributes")
                        or format_hint
                        or ""
                    ).strip()

                lang_val = language_hint
                for lang in ("English", "Telugu", "Hindi", "Tamil", "Malayalam", "Kannada"):
                    if lang.lower() in fmt_val.lower():
                        lang_val = lang
                        break

                shows.append({
                    "show_id": f"{venue_code}|{session_id}|{show_date}",
                    "venue_code": venue_code,
                    "venue_name": venue_name,
                    "session_id": session_id,
                    "show_seat_no": show_seat_no,
                    "event_code": event_code,
                    "date_code": show_date,
                    "show_time": str(data.get("showTime") or rs.get("title") or rs.get("showTime") or "").strip(),
                    "language": lang_val,
                    "format": fmt_val,
                    "screen": str(data.get("screenName") or rs.get("screenName") or "").strip(),
                    "avail_status": str(data.get("availStatus") or ""),
                    "booking_url": (
                        f"{BMS_BASE}/movies/{region_slug}/{movie_slug}/seat-layout/"
                        f"{event_code}/{venue_code}/{session_id}/{show_date}"
                    ),
                })

    old_dates = ((state.get("showtimesByEvent") or {}).get("showDates")) or {}
    if isinstance(old_dates, dict) and isinstance(old_dates.get(target_date), dict):
        ddata = old_dates[target_date]
        svenues = ((ddata.get("primaryStatic") or {}).get("data") or {}).get("venues") or {}
        widgets = ((ddata.get("dynamic") or {}).get("data") or {}).get("showtimeWidgets") or []
        parse_cards(widgets, svenues)

    queries = (state.get("showtimesFunctionalApi") or {}).get("queries") or {}
    for q in queries.values():
        data = (q.get("data") or {}).get("data")
        if isinstance(data, dict) and isinstance(data.get("showtimeWidgets"), list):
            parse_cards(data["showtimeWidgets"], {})

    return shows


def decode_bms_seat_layout(encoded: str) -> str:
    if "||" in encoded:
        return encoded
    encrypted = base64.b64decode(encoded, validate=True)
    decryptor = Cipher(algorithms.AES(BMS_SEAT_KEY), modes.CBC(bytes(16))).decryptor()
    padded = decryptor.update(encrypted) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return (unpadder.update(padded) + unpadder.finalize()).decode("utf-8")


def fetch_row_free_counts(show: dict) -> dict | None:
    boundary = f"----WebKitFormBoundary{random.randint(10**15, 10**16 - 1)}"
    fields = {
        "strAppCode": "WEB",
        "lngTransactionIdentifier": "0",
        "strCommand": "GETSEATLAYOUT",
        "strVenueCode": show["venue_code"],
        "strParam1": show["session_id"],
        "strParam2": "WEB",
        "strParam3": "",
        "strParam4": "",
        "strParam5": show.get("show_seat_no", "Y"),
        "strParam6": "N",
        "strParam7": "N",
        "strParam8": "",
        "strParam9": "",
        "strParam10": "",
        "strFormat": "json",
    }
    body = (
        "".join(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n' for k, v in fields.items())
        + f"--{boundary}--\r\n"
    ).encode("utf-8")

    try:
        resp = _SESSION.post(
            BMS_SEAT_ENDPOINT,
            headers={
                "Accept": "application/json, text/plain, */*",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Origin": BMS_BASE,
                "Referer": f"{BMS_BASE}/",
                "x-app-code": "WEB",
                "x-bms-id": f"1.{random.randrange(1, 1_000_000_000)}.{random.randrange(1, 10**13)}",
            },
            data=body,
        )
        payload = resp.json()
        env = payload.get("BookMyShow") or payload.get("bookmyshow") or {}
        if str(env.get("blnSuccess")).lower() != "true":
            return None
        encoded = env.get("strData") or ""
        if not encoded:
            return None
        layout = decode_bms_seat_layout(encoded)
        _, row_section = layout.split("||", 1)

        rows_parsed = []
        for idx, raw_row in enumerate(filter(None, row_section.split("|"))):
            parts = raw_row.split(":")
            if len(parts) < 2:
                continue
            row_id, row_label, *raw_seats = parts
            free_count = 0
            total_valid = 0
            for rs in raw_seats:
                token = rs.split("+")[0]
                if len(token) < 2 or not token[1].isdigit():
                    continue
                status_code = int(token[1])
                if status_code == 0:
                    continue
                total_valid += 1
                if status_code in (1, 4):
                    free_count += 1
            if total_valid > 0:
                try:
                    order = int(row_id)
                except ValueError:
                    order = idx
                rows_parsed.append({"label": row_label.strip(), "order": order, "free": free_count})

        if not rows_parsed:
            return None

        min_order = min(r["order"] for r in rows_parsed)
        max_order = max(r["order"] for r in rows_parsed)
        row_map = {}
        for r in rows_parsed:
            tag = " (bottom row)" if r["order"] == max_order else (" (top row)" if r["order"] == min_order else "")
            row_map[r["label"]] = {"free": r["free"], "tag": tag, "order": r["order"]}

        return {"total_free": sum(r["free"] for r in rows_parsed), "rows": row_map}
    except Exception:
        return None


def matches_filters(show: dict, watch: dict) -> bool:
    theatre_filter = (watch.get("theatre") or "").strip().lower()
    if theatre_filter and theatre_filter not in show["venue_name"].lower():
        return False

    screen_filter = (watch.get("screen") or "").strip()
    if screen_filter:
        keywords = [k.strip().lower() for k in screen_filter.split(",") if k.strip()]
        haystack = f"{show['screen']} {show['format']}".lower()
        if not any(kw in haystack for kw in keywords):
            return False

    time_filter = (watch.get("time") or "").strip().lower()
    if time_filter and time_filter in TIME_WINDOWS:
        lo, hi = TIME_WINDOWS[time_filter]
        for fmt in ("%I:%M %p", "%I:%M%p", "%H:%M"):
            try:
                dt = datetime.strptime(show["show_time"].upper(), fmt)
                hhmm = dt.hour * 100 + dt.minute
                if not (lo <= hhmm < hi):
                    return False
                break
            except ValueError:
                continue

    return True


def format_date_display(date_code: str) -> str:
    try:
        return datetime.strptime(date_code, "%Y%m%d").strftime("%a %d %b").replace(" 0", " ")
    except ValueError:
        return date_code


def build_notification_message(movie_title: str, region_slug: str, show: dict, seat_info: dict, prev_rows: dict) -> str:
    city_title = region_slug.replace("-", " ").title()
    venue_display = show["venue_name"]
    if city_title.lower() not in venue_display.lower():
        venue_display = f"{venue_display}: {city_title}"

    meta_parts = [format_date_display(show["date_code"])]
    if show["show_time"]:
        meta_parts.append(show["show_time"])
    if show["language"]:
        meta_parts.append(show["language"])
    if show["format"]:
        meta_parts.append(show["format"])
    if show["screen"]:
        meta_parts.append(show["screen"].upper())
        if show["screen"].title() != show["screen"].upper():
            meta_parts.append(show["screen"].title())
    meta_line = " · ".join(meta_parts)

    rows = seat_info["rows"]
    ordered_labels = sorted(rows.keys(), key=lambda lbl: rows[lbl]["order"], reverse=True)

    delta_lines = []
    for lbl in ordered_labels:
        curr_free = rows[lbl]["free"]
        old_free = prev_rows.get(lbl, 0)
        if curr_free > old_free:
            delta_lines.append(f"Row {lbl}{rows[lbl]['tag']}: {old_free} → {curr_free} free")

    if not delta_lines:
        for lbl in ordered_labels:
            if rows[lbl]["free"] > 0:
                delta_lines.append(f"Row {lbl}{rows[lbl]['tag']}: 0 → {rows[lbl]['free']} free")

    rows_block = "\n".join(delta_lines) if delta_lines else "Showtime listed (check layout for seats)"
    return (
        f"🎟️ Seats just opened\n"
        f"{movie_title}\n"
        f"📍 {venue_display}\n"
        f"📅 {meta_line}\n\n"
        f"{rows_block}\n\n"
        f"{seat_info['total_free']} seats free in this show now.\n"
        f"{show['booking_url']}"
    )


def collect_all_shows_for_movie(base_url: str, date_override: str = "") -> tuple[str, list[dict]]:
    """Fetch all formats and open dates once per movie URL (shared across all theatre watches)."""
    base_event_code, region_slug, explicit_date = parse_bms_url(base_url)
    if not base_event_code:
        return region_slug, []

    movie_slug = movie_slug_from_url(base_url)
    refs = discover_event_refs(region_slug, movie_slug, base_event_code)
    raw_dates = (date_override or explicit_date or "").replace("-", "").strip()
    target_dates = [d.strip() for d in raw_dates.split(",") if d.strip()]
    today_ist = datetime.now(IST).strftime("%Y%m%d")

    all_shows: list[dict] = []
    seen_shows: set[str] = set()

    for ref in refs:
        ecode = ref["code"]
        probe_date = target_dates[0] if target_dates else today_ist
        probe_url = f"{BMS_BASE}/movies/{region_slug}/{movie_slug}/buytickets/{ecode}/{probe_date}"
        probe_state = extract_initial_state(fetch_html(probe_url))
        if not probe_state:
            continue

        open_dates = collect_open_date_codes(probe_state)
        if target_dates:
            dates_to_check = [d for d in target_dates if d in open_dates]
        else:
            dates_to_check = sorted(d for d in open_dates if d >= today_ist)

        for dcode in dates_to_check:
            state_obj = (
                probe_state
                if dcode == probe_date
                else extract_initial_state(
                    fetch_html(f"{BMS_BASE}/movies/{region_slug}/{movie_slug}/buytickets/{ecode}/{dcode}")
                )
            )
            for s in extract_shows_for_date(
                state_obj,
                target_date=dcode,
                region_slug=region_slug,
                movie_slug=movie_slug,
                event_code=ecode,
                format_hint=ref.get("dimension", ""),
                language_hint=ref.get("language", ""),
            ):
                if s["show_id"] not in seen_shows:
                    seen_shows.add(s["show_id"])
                    all_shows.append(s)

    return region_slug, all_shows


def main():
    t0 = time.time()
    if not os.path.exists(WATCHES_FILE):
        print(f"Missing {WATCHES_FILE}", flush=True)
        return

    with open(WATCHES_FILE, "r", encoding="utf-8") as f:
        watches = json.load(f)

    all_state = {}
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                all_state = json.load(f)
        except Exception:
            all_state = {}

    # Group watches by (url, date) so we scrape each movie once instead of N times
    grouped_shows: dict[tuple[str, str], tuple[str, list[dict]]] = {}
    for w in watches:
        key = (w["url"], (w.get("date") or "").strip())
        if key not in grouped_shows:
            print(f"Fetching movie schedules: {w['url']}", flush=True)
            grouped_shows[key] = collect_all_shows_for_movie(w["url"], key[1])

    # Filter matching shows across all watches
    matched_items: list[tuple[str, dict, dict]] = []
    for watch in watches:
        wid = hashlib.sha1(
            f"{watch.get('label','')}|{watch.get('url','')}|{watch.get('theatre','')}|{watch.get('screen','')}".encode()
        ).hexdigest()[:12]
        region_slug, shows = grouped_shows[(watch["url"], (watch.get("date") or "").strip())]
        for show in shows:
            if show.get("avail_status") != "0" and matches_filters(show, watch):
                matched_items.append((wid, watch, {**show, "_region": region_slug}))

    # Fetch seat maps concurrently for any matched shows
    unique_shows = {item[2]["show_id"]: item[2] for item in matched_items}
    seat_results: dict[str, dict | None] = {}
    if unique_shows:
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {sid: pool.submit(fetch_row_free_counts, sh) for sid, sh in unique_shows.items()}
            for sid, fut in futures.items():
                seat_results[sid] = fut.result()

    all_alerts: list[str] = []
    for wid, watch, show in matched_items:
        watch_state = all_state.setdefault(wid, {})
        sid = show["show_id"]
        prev_entry = watch_state.get(sid) or {}
        prev_rows = prev_entry.get("rows") or {}
        movie_title = watch.get("movie") or (
            watch["label"].split("—")[0].strip() if "—" in watch.get("label", "") else "Movie"
        )

        seat_info = seat_results.get(sid)
        if not seat_info:
            if not prev_entry.get("seen"):
                all_alerts.append(
                    f"🎟️ Seats just opened\n{movie_title}\n"
                    f"📍 {show['venue_name']}: {show['_region'].title()}\n"
                    f"📅 {format_date_display(show['date_code'])} · {show['show_time']} · {show['language']} · {show['format']} · {show['screen']}\n\n"
                    f"Showtime opened (tap link to pick seats)\n{show['booking_url']}"
                )
                watch_state[sid] = {"seen": True, "rows": {}, "total_free": 0}
            continue

        curr_rows = {lbl: info["free"] for lbl, info in seat_info["rows"].items()}
        if any(curr_rows.get(lbl, 0) > prev_rows.get(lbl, 0) for lbl in curr_rows):
            all_alerts.append(build_notification_message(movie_title, show["_region"], show, seat_info, prev_rows))

        watch_state[sid] = {
            "seen": True,
            "rows": curr_rows,
            "total_free": seat_info["total_free"],
            "updated_at": datetime.now(IST).isoformat(timespec="seconds"),
        }

    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(all_state, f, indent=2)

    print(f"Done in {round(time.time() - t0, 2)}s | Matched shows: {len(matched_items)} | Alerts: {len(all_alerts)}", flush=True)
    for msg in all_alerts:
        print(msg, flush=True)
        if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
            send_telegram(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, msg)
        if SMTP_USER and SMTP_PASS and EMAIL_TO:
            send_email(SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS, EMAIL_TO, "BMS Ticket Alert", msg)


if __name__ == "__main__":
    main()
