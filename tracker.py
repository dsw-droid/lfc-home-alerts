#!/usr/bin/env python3
"""
Liverpool FC men's HOME ticket-info tracker.

Every run:
  1. Opens the LFC tickets page, clicks "Load More" until every fixture is shown,
     and keeps only men's games at Anfield.
  2. Opens each fixture's page and pulls out every dated entry
     (members sale registration, ballot registration, sale dates...).
  3. Compares with state.json and sends a phone push (via ntfy) for anything
     NEW or CHANGED.
  4. Writes calendar.ics (one event per date) that you can subscribe to from
     Google / Apple / Outlook calendar.

Usage:
  python tracker.py                 # normal run
  python tracker.py --dry-run       # print alerts, don't send, don't save state
  python tracker.py --test-notify   # send a test push and exit
  python tracker.py --build-site    # write _site/ data (data.json, config.json, calendar.ics); no scraping
  python tracker.py --build-calendar  # rebuild calendar.ics from state.json (no scraping)

Environment:
  VAPID_SEED / PUSH_SUBSCRIPTION   app (web push) alerts - see the app's Alerts card
  NTFY_TOPIC   (optional if using the app) your private ntfy topic name
  NTFY_SERVER  (optional) default https://ntfy.sh
  NTFY_TOKEN   (optional) access token if your topic is protected
  STATE_FILE   (optional) default state.json
  CALENDAR_FILE (optional) default calendar.ics
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

LIST_URL = "https://www.liverpoolfc.com/tickets?category=mens"
# Fixture cards only: the site's news-ticker banner also links to match pages but is hidden/not a card.
MATCH_LINK = 'a[href*="/tickets/match/"]:not([class*="ticker"])'
HOME_VENUE = "anfield"
MAX_FAILURES_BEFORE_ALERT = 4  # consecutive broken runs before you get a "tracker is broken" push

STATE_FILE = Path(os.environ.get("STATE_FILE", "state.json"))
CALENDAR_FILE = Path(os.environ.get("CALENDAR_FILE", "calendar.ics"))
PROFILE_FILE = Path(os.environ.get("PROFILE_FILE", "profile.json"))
SITE_DIR = Path(os.environ.get("SITE_DIR", "_site"))
_REPO = os.environ.get("GITHUB_REPOSITORY", "")
SITE_URL = os.environ.get("SITE_URL") or (
    f"https://{_REPO.split('/')[0].lower()}.github.io/{_REPO.split('/')[1]}/" if "/" in _REPO else "")
VAPID_SEED = os.environ.get("VAPID_SEED")                # any long random string; keys are derived from it
PUSH_SUBSCRIPTION = os.environ.get("PUSH_SUBSCRIPTION")  # JSON copied from the app (one object or a list)
ALARM_MINUTES = 15   # reminder before each calendar event (honoured by Apple/Outlook)
CLOSE_ALARM_MINUTES = 60
EVENT_MINUTES = 30   # length of each calendar event
LONDON = ZoneInfo("Europe/London")
_FALLBACK_STAMP = "20260101T000000Z"
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC")
NTFY_TOKEN = os.environ.get("NTFY_TOKEN")

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# --------------------------------------------------------------------------- #
# Parsing (pure functions - covered by test_tracker.py)
# --------------------------------------------------------------------------- #

_DAYS = "Mon|Tue|Wed|Thu|Fri|Sat|Sun"
# e.g. "Tue 17 Nov 2026, 11:00am"
_DATE = (
    rf"(?:{_DAYS})[a-z]*\.?\s+\d{{1,2}}\s+[A-Z][a-z]{{2,8}}\s+\d{{4}},?"
    rf"\s+\d{{1,2}}[:.]\d{{2}}\s*(?i:[ap]m)"
)
# A line that is just "[STATUS IN CAPS]<date>", e.g. "REGISTRATION ENDEDTue 17 Nov 2026, 11:00am"
_LINE_RE = re.compile(rf"^(?P<status>[A-Z][A-Z0-9 \-/&']*?)?\s*(?P<date>{_DATE})$")
_SKIP_TITLES = {"read more", "read less", "buy now", "register now"}
_KICKOFF_RE = re.compile(r"\b\d{2}:\d{2}\s*/\s*[A-Za-z]{3}\s+\d{1,2}\s+[A-Za-z]{3,9}\b")


def clean(s: str) -> str:
    return re.sub(r"\s+", " ", s.replace("\xa0", " ")).strip()


def _is_status(line: str) -> bool:
    return line.isupper() and len(line) < 40


_MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
# "...until 10am Wednesday 18 November." -> closing time (only some sales say it)
_UNTIL_RE = re.compile(
    rf"\b(?:until|closes?(?:\s+at)?)\s+(\d{{1,2}})(?:[:.](\d{{2}}))?\s*([ap]m)\s+(?:on\s+)?({_DAYS})[a-z]*\s+(\d{{1,2}})\s+([A-Za-z]{{3,9}})",
    re.I)


def parse_close(lines: list[str], open_date: str) -> str | None:
    """Look for a closing time in the text under a sale; returns it in the same format as the opening date."""
    o = re.search(r"(\d{1,2})\s+([A-Za-z]{3})[A-Za-z]*\s+(\d{4})", open_date)
    for l in lines:
        if _LINE_RE.match(l):          # reached the next sale
            break
        m = _UNTIL_RE.search(l)
        if m and o:
            h, mm, ap, dow, day, mon = m.groups()
            month, omonth = _MONTHS.get(mon[:3].lower()), _MONTHS.get(o.group(2).lower())
            if not month or not omonth:
                continue
            year = int(o.group(3)) + (1 if month < omonth else 0)
            return f"{dow[:3].title()} {int(day)} {mon[:3].title()} {year}, {int(h):02d}:{mm or '00'}{ap.lower()}"
    return None


def parse_entries(text: str) -> dict[str, dict]:
    """Return {title: {"date", "status", "close"}} for every dated block on a match page."""
    lines = [l for l in (clean(x) for x in text.splitlines()) if l]
    entries: dict[str, dict] = {}
    for i, line in enumerate(lines):
        m = _LINE_RE.match(line)
        if not m:
            continue
        status = (m.group("status") or "").strip()
        if not status and i > 0 and _is_status(lines[i - 1]):
            status = lines[i - 1]
        j = next((k for k in range(i + 1, min(i + 4, len(lines))) if lines[k].lower() not in _SKIP_TITLES), None)
        if j is None:
            continue
        title = lines[j]
        date = clean(m.group("date"))
        base, n = title, 2
        while title in entries:  # two blocks with the same heading
            title, n = f"{base} #{n}", n + 1
        entries[title] = {"date": date, "status": status, "close": parse_close(lines[j + 1 : j + 6], date)}
    return entries


def diff_entries(old: dict[str, str], new: dict[str, dict]) -> list[tuple[str, str, str, str | None]]:
    """Return [(kind, title, new_date, old_date)] where kind is 'new' or 'changed'."""
    out = []
    for title, e in new.items():
        prev = old.get(title)
        if prev is None:
            out.append(("new", title, e["date"], None))
        elif prev != e["date"]:
            out.append(("changed", title, e["date"], prev))
    return out


# --------------------------------------------------------------------------- #
# Who each sale is for. profile.json lists the groups to hide; hidden sales are
# dropped from alerts, the calendar feed and the app (they stay in state.json).
# --------------------------------------------------------------------------- #

AUDIENCES = {
    "sth": "Season ticket holders",
    "red": "All Red Members",
    "additional": "Additional Members",
    "local": "Local ballots",
    "young": "Young Adult Area",
    "priority": "Priority Right Holders",
    "access": "Wheelchair / ambulant access",
}


def audiences(title: str) -> set[str]:
    """Which groups a sale is for. Empty set = not recognised, so it is always shown."""
    t = title.lower()
    if re.search(r"wheelchair|ambulant", t):
        return {"access"}
    if "priority right" in t:
        return {"priority"}
    if "young adult" in t:
        return {"young"}
    if "ballot" in t:
        return {"local"}
    if "additional members" in t:
        return {"additional"}
    tags = set()
    if "season ticket holder" in t:
        tags.add("sth")
    if "red members" in t:
        tags.add("red")
    return tags


def is_relevant(title: str, hidden: set[str]) -> bool:
    tags = audiences(title)
    return not tags or bool(tags - hidden)


def load_hidden() -> set[str]:
    try:
        hide = set(json.loads(PROFILE_FILE.read_text()).get("hide", []))
    except (OSError, ValueError, AttributeError):
        return set()
    for k in sorted(hide - set(AUDIENCES)):
        print(f"profile.json: unknown group {k!r} (ignored)", file=sys.stderr)
    return hide & set(AUDIENCES)


def is_mens_home(href: str, card_text: str) -> bool:
    slug = href.rstrip("/").rsplit("/", 1)[-1].lower()
    text = card_text.lower()
    if "women" in slug or "women" in text:
        return False
    return HOME_VENUE in text


def select_home_urls(cards: list[dict]) -> list[str]:
    """cards = [{"href", "text"}]. Keep a match if ANY link to it is a men's home card.
    (A banner/ticker link to the same match must not hide the real card.)"""
    order: list[str] = []
    home: set[str] = set()
    for c in cards:
        href = c["href"].split("?")[0]
        if href not in order:
            order.append(href)
        if is_mens_home(href, clean(c["text"])):
            home.add(href)
    return [h for h in order if h in home]


def slug_of(url: str) -> str:
    return url.split("?")[0].rstrip("/").rsplit("/", 1)[-1]


def pretty_slug(slug: str) -> str:
    return re.sub(r"\s+", " ", slug.replace("-", " ")).title()


# --------------------------------------------------------------------------- #
# Browser scraping
# --------------------------------------------------------------------------- #

def _dismiss_cookie_banner(page) -> None:
    try:
        btn = page.get_by_role("button", name=re.compile(r"accept( all)?( cookies)?", re.I)).first
        if btn.is_visible(timeout=2000):
            btn.click()
    except Exception:
        pass


def discover_home_matches(page) -> list[str]:
    page.goto(LIST_URL, wait_until="domcontentloaded", timeout=60_000)
    page.wait_for_selector(MATCH_LINK, state="attached", timeout=45_000)
    _dismiss_cookie_banner(page)

    load_more = page.locator("button, a").filter(has_text=re.compile(r"^\s*load more\s*$", re.I))
    for _ in range(40):
        before = page.locator(MATCH_LINK).count()
        try:
            if load_more.count() == 0 or not load_more.first.is_visible():
                break
            load_more.first.click()
        except Exception:
            break
        page.wait_for_timeout(1500)
        if page.locator(MATCH_LINK).count() <= before:
            break

    cards = page.eval_on_selector_all(
        MATCH_LINK, "els => els.map(e => ({href: e.href, text: e.innerText}))"
    )
    return select_home_urls(cards)


def fetch_match(page, url: str) -> dict:
    resp = page.goto(url, wait_until="domcontentloaded", timeout=60_000)
    if resp is not None and resp.status >= 400:
        raise RuntimeError(f"HTTP {resp.status}")
    try:
        page.wait_for_selector("h2", state="attached", timeout=20_000)
    except Exception:
        raise RuntimeError("page did not render (no headings)")
    try:
        page.wait_for_load_state("networkidle", timeout=10_000)
    except Exception:
        pass

    body = page.inner_text("body")
    h2 = [t for t in (clean(x) for x in page.locator("h2").all_inner_texts()) if t]
    name = None
    for i, heading in enumerate(h2[:-1]):
        if heading.lower().startswith("liverpool") and len(heading) + len(h2[i + 1]) < 60:
            name = f"{heading} v {h2[i + 1]}"
            break
    kickoff = _KICKOFF_RE.search(body)
    return {
        "name": name or pretty_slug(slug_of(url)),
        "kickoff": clean(kickoff.group(0)) if kickoff else "",
        "entries": parse_entries(body),
    }


# --------------------------------------------------------------------------- #
# Notifications (ntfy)
# --------------------------------------------------------------------------- #

def vapid_keys(seed: str) -> tuple[str, str]:
    """Derive a VAPID key pair from a secret seed -> (private_b64url, public_b64url)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    n = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551  # P-256 group order
    d = int.from_bytes(hashlib.sha256(b"lfc-vapid:" + seed.encode()).digest(), "big") % (n - 1) + 1
    pub = ec.derive_private_key(d, ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    b64 = lambda raw: base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    return b64(d.to_bytes(32, "big")), b64(pub)


def send_webpush(title: str, body: str) -> int:
    """Push to every subscription in PUSH_SUBSCRIPTION. Never raises; returns the number delivered."""
    if not (VAPID_SEED and PUSH_SUBSCRIPTION):
        return 0
    from py_vapid import Vapid02
    from pywebpush import WebPushException, webpush
    try:
        subs = json.loads(PUSH_SUBSCRIPTION)
    except ValueError:
        print("PUSH_SUBSCRIPTION is not valid JSON", file=sys.stderr)
        return 0
    subs = subs if isinstance(subs, list) else [subs]
    vapid = Vapid02.from_raw(vapid_keys(VAPID_SEED)[0].encode())
    payload = json.dumps({"title": title, "body": body, "url": SITE_URL or "./"})
    sent = 0
    for sub in subs:
        try:
            webpush(sub, payload, vapid_private_key=vapid, ttl=86400, headers={"Urgency": "high"},
                    vapid_claims={"sub": re.match(r"https://[^/]+", SITE_URL).group(0) if SITE_URL else "mailto:tracker@example.com"})
            sent += 1
        except WebPushException as e:
            code = getattr(e.response, "status_code", None)
            hint = " - subscription expired: re-enable alerts in the app and update PUSH_SUBSCRIPTION" if code in (404, 410) else ""
            print(f"web push failed ({code}){hint}: {e}", file=sys.stderr)
        except Exception as e:
            print(f"web push error: {e}", file=sys.stderr)
    return sent


def notify(title: str, message: str, click: str | None = None, priority: int = 4,
           tags: list[str] | None = None) -> None:
    """Send via the app (web push) and/or ntfy, whichever are configured."""
    use_push = bool(VAPID_SEED and PUSH_SUBSCRIPTION)
    if not (NTFY_TOPIC or use_push):
        raise SystemExit("Set VAPID_SEED + PUSH_SUBSCRIPTION (app alerts) and/or NTFY_TOPIC")
    if NTFY_TOPIC:
        payload = {"topic": NTFY_TOPIC, "title": title, "message": message,
                   "priority": priority, "tags": tags or []}
        if click:
            payload["click"] = click
        headers = {"Authorization": f"Bearer {NTFY_TOKEN}"} if NTFY_TOKEN else {}
        requests.post(NTFY_SERVER, json=payload, headers=headers, timeout=20).raise_for_status()
    if use_push:
        send_webpush(title, message)


def build_alert(name: str, kickoff: str, changes) -> tuple[str, str]:
    title = f"{name} – ticket info"
    if kickoff:
        title += f" ({kickoff.split('/')[-1].strip().title()})"
    lines = []
    for kind, t, new_date, old_date in changes:
        if kind == "new":
            lines.append(f"• {t}: {new_date}")
        else:
            lines.append(f"• {t}: {old_date} → {new_date} (CHANGED)")
    return title, "\n".join(lines)


def _left(td: timedelta) -> str:
    h, m = divmod(max(0, int(td.total_seconds() // 60)), 60)
    return f"{h}h {m:02d}m" if h else f"{m}m"


def closing_soon(matches: dict, hidden: set[str], now: datetime, window: timedelta = timedelta(hours=3)):
    """[(slug, rec, [(title, close_text, close_dt, key)])] for open sales that close within `window`."""
    out = []
    for slug, rec in matches.items():
        sent, items = set(rec.get("closing_sent", [])), []
        for title, close in rec.get("closes", {}).items():
            end, start = parse_dt(close), parse_dt(rec.get("entries", {}).get(title, ""))
            key = f"{title}|{close}"
            if end and start and start <= now < end <= now + window and key not in sent and is_relevant(title, hidden):
                items.append((title, close, end, key))
        if items:
            out.append((slug, rec, items))
    return out


def build_closing_alert(name: str, items, now: datetime) -> tuple[str, str]:
    lines = [f"• {t}: closes {c} (in {_left(end - now)})" for t, c, end, _k in items]
    return f"{name} – closing soon", "\n".join(lines)


# --------------------------------------------------------------------------- #
# Calendar feed (.ics)
# --------------------------------------------------------------------------- #

_DT_RE = re.compile(r"(\d{1,2})\s+([A-Za-z]{3})[A-Za-z]*\s+(\d{4}),?\s+(\d{1,2})[:.](\d{2})\s*([ap])m", re.I)


def parse_dt(s: str) -> datetime | None:
    """'Tue 17 Nov 2026, 11:00am' (UK local time) -> aware UTC datetime."""
    m = _DT_RE.search(s)
    if not m:
        return None
    day, mon, year, hh, mm, ap = m.groups()
    month = _MONTHS.get(mon.lower())
    if not month:
        return None
    hour = int(hh) % 12 + (12 if ap.lower() == "p" else 0)
    try:
        return datetime(int(year), month, int(day), hour, int(mm), tzinfo=LONDON).astimezone(timezone.utc)
    except ValueError:
        return None


_KICK_RE = re.compile(r"(\d{1,2}):(\d{2})\s*/\s*([A-Za-z]{3})\w*\s+(\d{1,2})\s+([A-Za-z]{3})")
_DOW = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def parse_kickoff(kickoff: str, now: datetime | None = None) -> datetime | None:
    """'19:30/WED 2 DEC' (UK time, no year) -> aware UTC datetime. The year is the one where the weekday matches."""
    m = _KICK_RE.search(kickoff or "")
    if not m:
        return None
    hh, mm, dow, day, mon = m.groups()
    month = _MONTHS.get(mon.lower())
    if not month:
        return None
    now = now or datetime.now(timezone.utc)
    for year in (now.year, now.year + 1, now.year - 1):
        try:
            d = datetime(year, month, int(day), int(hh), int(mm), tzinfo=LONDON)
        except ValueError:
            continue
        if _DOW[d.weekday()] == dow.lower():
            return d.astimezone(timezone.utc)
    return None


def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _fold(line: str) -> str:
    """RFC 5545 line folding: max 75 octets per line, continuation lines start with a space."""
    parts, cur = [], ""
    for ch in line:
        limit = 74 if parts else 75
        if len((cur + ch).encode()) > limit:
            parts.append(cur)
            cur = ch
        else:
            cur += ch
    parts.append(cur)
    return "\r\n ".join(parts)


def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y%m%dT%H%M%SZ")


def build_ics(matches: dict, hidden: set[str] | None = None) -> str:
    hidden = load_hidden() if hidden is None else hidden
    events = []
    for slug, rec in matches.items():
        for title, date in rec.get("entries", {}).items():
            if not is_relevant(title, hidden):
                continue
            start = parse_dt(date)
            close = rec.get("closes", {}).get(title)
            end = parse_dt(close) if close else None
            if start is None:
                print(f"  ! calendar: could not read date {date!r} for {slug}/{title}", file=sys.stderr)
                continue
            stamp = rec.get("updated", {}).get(title, _FALLBACK_STAMP)
            stamp_dt = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            seq = max(0, int((stamp_dt - datetime(2026, 1, 1, tzinfo=timezone.utc)).total_seconds() // 60))
            name = rec.get("name") or pretty_slug(slug)
            uid = f"{slug}--{re.sub(r'[^a-z0-9]+', '-', title.lower()).strip('-')}@lfc-ticket-tracker"
            summary = f"🎟️ {name}: {title}"
            desc = (f"{title} for {name}"
                    + (f" (kick-off {rec['kickoff']})" if rec.get("kickoff") else "")
                    + ".\nStart time as listed on the LFC match page. "
                    + (f"Closes {close}. Eligibility is on the page:" if end else "Closing time and eligibility are on the page:")
                    + f"\n{rec.get('url', '')}")

            def make(uid, s, e, summ, d, alarm):
                ev = ["BEGIN:VEVENT", f"UID:{uid}", f"DTSTAMP:{stamp}", f"LAST-MODIFIED:{stamp}", f"SEQUENCE:{seq}",
                      f"DTSTART:{_fmt(s)}", f"DTEND:{_fmt(e)}", f"SUMMARY:{_esc(summ)}", f"DESCRIPTION:{_esc(d)}"]
                if rec.get("url"):
                    ev.append(f"URL:{rec['url']}")
                ev += ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{_esc(summ)}",
                       f"TRIGGER:-PT{alarm}M", "END:VALARM", "END:VEVENT"]
                events.append((s, uid, ev))

            make(uid, start, start + timedelta(minutes=EVENT_MINUTES), summary, desc, ALARM_MINUTES)
            if end:
                make(uid.replace("@", "--closes@"), end, end + timedelta(minutes=EVENT_MINUTES),
                     f"⏳ Closes: {name}: {title}", f"{title} for {name} closes now.\n{rec.get('url', '')}", CLOSE_ALARM_MINUTES)
    events.sort(key=lambda e: (e[0], e[1]))

    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//lfc-ticket-tracker//EN", "CALSCALE:GREGORIAN",
             "METHOD:PUBLISH", "X-WR-CALNAME:LFC home ticket dates", "X-WR-TIMEZONE:Europe/London",
             "REFRESH-INTERVAL;VALUE=DURATION:PT1H", "X-PUBLISHED-TTL:PT1H"]
    for _, _, ev in events:
        lines += ev
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(l) for l in lines) + "\r\n"


def write_calendar(state: dict) -> int:
    """Write calendar.ics if its content changed. Returns the number of events."""
    data = build_ics(state.get("matches", {})).encode("utf-8")
    if not CALENDAR_FILE.exists() or CALENDAR_FILE.read_bytes() != data:
        CALENDAR_FILE.write_bytes(data)
    return data.count(b"BEGIN:VEVENT")


def build_site_data(state: dict, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    hidden = load_hidden()
    cutoff = _fmt(now - timedelta(days=3))
    matches = []
    for slug, rec in sorted(state.get("matches", {}).items()):
        if rec.get("last_seen", "9") < cutoff:   # no longer on the fixtures list
            continue
        kick = parse_kickoff(rec.get("kickoff", ""), now)
        if kick and kick + timedelta(hours=3) < now:   # game has been played
            continue
        entries = []
        for title, date in rec.get("entries", {}).items():
            dt = parse_dt(date)
            close = rec.get("closes", {}).get(title)
            cdt = parse_dt(close) if close else None
            entries.append({"title": title, "date": date, "iso": dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None,
                            "close": close, "closeIso": cdt.strftime("%Y-%m-%dT%H:%M:%SZ") if cdt else None,
                            "aud": sorted(audiences(title))})
        matches.append({"name": rec.get("name") or pretty_slug(slug), "kickoff": rec.get("kickoff", ""),
                        "url": rec.get("url", ""), "entries": entries,
                        "kick": kick.strftime("%Y-%m-%dT%H:%M:%SZ") if kick else None})
    checked = state.get("last_ok")
    return {"checked": datetime.strptime(checked, "%Y%m%dT%H%M%SZ").strftime("%Y-%m-%dT%H:%M:%SZ") if checked else None,
            "alerts": state.get("alerts", [])[:30], "matches": matches,
            "defaultHide": sorted(hidden), "audiences": AUDIENCES}


def write_site(state: dict) -> None:
    """Write data.json, config.json and calendar.ics into the folder that gets published."""
    SITE_DIR.mkdir(exist_ok=True)
    write_calendar(state)
    (SITE_DIR / "data.json").write_text(json.dumps(build_site_data(state), ensure_ascii=False))
    pub = vapid_keys(VAPID_SEED)[1] if VAPID_SEED else None
    (SITE_DIR / "config.json").write_text(json.dumps({"vapidPublicKey": pub}))
    if CALENDAR_FILE.exists():
        (SITE_DIR / "calendar.ics").write_bytes(CALENDAR_FILE.read_bytes())
    print(f"site data written to {SITE_DIR}/ ({len(state.get('matches', {}))} matches known)")


# --------------------------------------------------------------------------- #
# State + main
# --------------------------------------------------------------------------- #

def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"initialised": False, "consecutive_failures": 0, "last_total_entries": 0, "matches": {}}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True, ensure_ascii=False) + "\n")


def record_failure(state: dict, reason: str, dry_run: bool) -> None:
    state["consecutive_failures"] = state.get("consecutive_failures", 0) + 1
    print(f"FAILURE ({state['consecutive_failures']}): {reason}", file=sys.stderr)
    if not dry_run:
        if state["consecutive_failures"] == MAX_FAILURES_BEFORE_ALERT:
            notify("LFC tracker may be broken",
                   f"{state['consecutive_failures']} runs in a row failed.\n{reason}\n"
                   "The site layout may have changed or is blocking the checker.",
                   priority=3, tags=["warning"])
        save_state(state)
    sys.exit(1)


def run(dry_run: bool) -> None:
    from playwright.sync_api import sync_playwright  # imported lazily so tests don't need it

    state = load_state()
    first_run = not state.get("initialised")
    matches = state.setdefault("matches", {})
    pending: list[tuple[str, str, list, str]] = []
    hidden = load_hidden()
    total_entries = failed_pages = 0
    now_stamp = _fmt(datetime.now(timezone.utc))

    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(user_agent=USER_AGENT, locale="en-GB", timezone_id="Europe/London")
        page = ctx.new_page()

        try:
            urls = discover_home_matches(page)
        except Exception as e:
            browser.close()
            record_failure(state, f"could not load fixture list: {e}", dry_run)
        if not urls:
            browser.close()
            record_failure(state, "no men's home fixtures found on the list page", dry_run)
        print(f"Found {len(urls)} men's home fixtures")

        for url in urls:
            slug = slug_of(url)
            try:
                info = fetch_match(page, url)
            except Exception as e:
                failed_pages += 1
                print(f"  ! {slug}: {e}", file=sys.stderr)
                continue
            total_entries += len(info["entries"])

            rec = matches.setdefault(slug, {"entries": {}})
            changes = diff_entries(rec["entries"], info["entries"])
            shown = [c for c in changes if is_relevant(c[1], hidden)]
            print(f"  {info['name']}: {len(info['entries'])} entries, {len(shown)} new/changed")
            if shown and not first_run:
                pending.append((info["name"], info["kickoff"], shown, url))
            for _kind, title, _new, _old in changes:
                rec.setdefault("updated", {})[title] = now_stamp

            rec.update(name=info["name"], kickoff=info["kickoff"], url=url)
            rec["last_seen"] = now_stamp
            rec["entries"].update({t: e["date"] for t, e in info["entries"].items()})  # cumulative
            rec.setdefault("closes", {}).update({t: e["close"] for t, e in info["entries"].items() if e.get("close")})
            time.sleep(1.5)
        browser.close()

    if failed_pages > len(urls) / 2:
        record_failure(state, f"{failed_pages}/{len(urls)} fixture pages failed to load", dry_run)
    if state.get("last_total_entries", 0) > 0 and total_entries == 0:
        record_failure(state, "parsed 0 sale/ballot entries across every fixture (layout change?)", dry_run)

    for name, kickoff, changes, url in pending:
        title, msg = build_alert(name, kickoff, changes)
        print(f"\nALERT: {title}\n{msg}")
        if not dry_run:
            notify(title, msg, click=url, tags=["soccer", "ticket"])
        state.setdefault("alerts", []).insert(0, {"t": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "title": title, "msg": msg})
        del state["alerts"][50:]

    now = datetime.now(timezone.utc)
    for _slug, rec, items in ([] if first_run else closing_soon(matches, hidden, now)):
        title, msg = build_closing_alert(rec.get("name") or _slug, items, now)
        print(f"\nALERT: {title}\n{msg}")
        if not dry_run:
            notify(title, msg, click=rec.get("url"), tags=["hourglass_flowing_sand", "ticket"])
        state.setdefault("alerts", []).insert(0, {"t": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "title": title, "msg": msg})
        del state["alerts"][50:]
        rec.setdefault("closing_sent", []).extend(k for *_x, k in items)

    if first_run and not dry_run:
        with_info = sum(1 for m in matches.values() if m["entries"])
        notify("LFC ticket tracker is live",
               f"Watching {len(urls)} men's home games. {with_info} already have dates "
               "(not alerted). You'll be pinged when new info appears or dates change.",
               priority=3, tags=["white_check_mark"])

    state.update(initialised=True, consecutive_failures=0, last_total_entries=total_entries, last_ok=now_stamp)
    if not dry_run:
        save_state(state)
        print(f"calendar.ics: {write_calendar(state)} events")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="print alerts; don't send or save state")
    ap.add_argument("--test-notify", action="store_true", help="send a test push and exit")
    ap.add_argument("--build-site", action="store_true", help="write calendar + site data files from state.json and exit")
    ap.add_argument("--build-calendar", action="store_true", help="rebuild calendar.ics from state.json and exit")
    args = ap.parse_args()

    if args.build_site:
        write_site(load_state())
        return
    if args.build_calendar:
        print(f"calendar.ics: {write_calendar(load_state())} events")
        return

    if args.test_notify:
        notify("LFC tracker test", "If you can read this, phone alerts work.", tags=["soccer"])
        print("Test notification sent.")
        return
    run(args.dry_run)


if __name__ == "__main__":
    main()
