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
  python tracker.py --build-calendar  # rebuild calendar.ics from state.json (no scraping)

Environment:
  NTFY_TOPIC   (required) your private ntfy topic name
  NTFY_SERVER  (optional) default https://ntfy.sh
  NTFY_TOKEN   (optional) access token if your topic is protected
  STATE_FILE   (optional) default state.json
  CALENDAR_FILE (optional) default calendar.ics
"""
from __future__ import annotations

import argparse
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
ALARM_MINUTES = 15   # reminder before each calendar event (honoured by Apple/Outlook)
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


def parse_entries(text: str) -> dict[str, dict]:
    """Return {title: {"date": ..., "status": ...}} for every dated block on a match page."""
    lines = [l for l in (clean(x) for x in text.splitlines()) if l]
    entries: dict[str, dict] = {}
    for i, line in enumerate(lines):
        m = _LINE_RE.match(line)
        if not m:
            continue
        status = (m.group("status") or "").strip()
        if not status and i > 0 and _is_status(lines[i - 1]):
            status = lines[i - 1]
        title = next((l for l in lines[i + 1 : i + 4] if l.lower() not in _SKIP_TITLES), None)
        if not title:
            continue
        base, n = title, 2
        while title in entries:  # two blocks with the same heading
            title, n = f"{base} #{n}", n + 1
        entries[title] = {"date": clean(m.group("date")), "status": status}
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

def notify(title: str, message: str, click: str | None = None, priority: int = 4,
           tags: list[str] | None = None) -> None:
    if not NTFY_TOPIC:
        raise SystemExit("NTFY_TOPIC is not set")
    payload = {"topic": NTFY_TOPIC, "title": title, "message": message,
               "priority": priority, "tags": tags or []}
    if click:
        payload["click"] = click
    headers = {"Authorization": f"Bearer {NTFY_TOKEN}"} if NTFY_TOKEN else {}
    r = requests.post(NTFY_SERVER, json=payload, headers=headers, timeout=20)
    r.raise_for_status()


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


# --------------------------------------------------------------------------- #
# Calendar feed (.ics)
# --------------------------------------------------------------------------- #

_DT_RE = re.compile(r"(\d{1,2})\s+([A-Za-z]{3})[A-Za-z]*\s+(\d{4}),?\s+(\d{1,2})[:.](\d{2})\s*([ap])m", re.I)
_MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}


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


def build_ics(matches: dict) -> str:
    events = []
    for slug, rec in matches.items():
        for title, date in rec.get("entries", {}).items():
            start = parse_dt(date)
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
                    + f".\nStart time as listed on the LFC match page. Closing time and eligibility are on the page:\n{rec.get('url', '')}")
            ev = ["BEGIN:VEVENT", f"UID:{uid}", f"DTSTAMP:{stamp}", f"LAST-MODIFIED:{stamp}", f"SEQUENCE:{seq}",
                  f"DTSTART:{_fmt(start)}", f"DTEND:{_fmt(start + timedelta(minutes=EVENT_MINUTES))}",
                  f"SUMMARY:{_esc(summary)}", f"DESCRIPTION:{_esc(desc)}"]
            if rec.get("url"):
                ev.append(f"URL:{rec['url']}")
            ev += ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{_esc(summary)}",
                   f"TRIGGER:-PT{ALARM_MINUTES}M", "END:VALARM", "END:VEVENT"]
            events.append((start, uid, ev))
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
            print(f"  {info['name']}: {len(info['entries'])} entries, {len(changes)} new/changed")
            if changes and not first_run:
                pending.append((info["name"], info["kickoff"], changes, url))
            for _kind, title, _new, _old in changes:
                rec.setdefault("updated", {})[title] = now_stamp

            rec.update(name=info["name"], kickoff=info["kickoff"], url=url)
            rec["entries"].update({t: e["date"] for t, e in info["entries"].items()})  # cumulative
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

    if first_run and not dry_run:
        with_info = sum(1 for m in matches.values() if m["entries"])
        notify("LFC ticket tracker is live",
               f"Watching {len(urls)} men's home games. {with_info} already have dates "
               "(not alerted). You'll be pinged when new info appears or dates change.",
               priority=3, tags=["white_check_mark"])

    state.update(initialised=True, consecutive_failures=0, last_total_entries=total_entries)
    if not dry_run:
        save_state(state)
        print(f"calendar.ics: {write_calendar(state)} events")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="print alerts; don't send or save state")
    ap.add_argument("--test-notify", action="store_true", help="send a test push and exit")
    ap.add_argument("--build-calendar", action="store_true", help="rebuild calendar.ics from state.json and exit")
    args = ap.parse_args()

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
