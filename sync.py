"""notes-sync: periodic page snapshot + change notifications.

Config via environment variables:
  TARGET_URL          page to check
  EMAIL_USER          SMTP login (Gmail address)
  EMAIL_APP_PASSWORD  Gmail app password
  EMAIL_TO            recipient (defaults to EMAIL_USER)
  STATE_FILE          optional, defaults to state.json
"""

import argparse
import html
import json
import os
import re
import smtplib
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from email.utils import formataddr
from html.parser import HTMLParser

MIN_ITEMS = 300          # fewer parsed items than this = page/parse broken
FAIL_LIMIT = 3           # consecutive failures before a "broken" mail
HEARTBEAT_DAYS = 7
KEEPALIVE_FILE = "keepalive.txt"

LAYOUT_CLASSES = {"btn", "pop", "apartment"}


# ---------------------------------------------------------------- parsing

class _ItemParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items = {}

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if "apartment" not in classes or "d-md-none" in classes:
            return  # not an item, or the duplicate mobile button
        status_class = next(
            (c for c in classes
             if c not in LAYOUT_CLASSES and not c.startswith(("d-", "rotate-"))),
            "",
        )
        title = (a.get("title") or a.get("id") or "").strip()
        info = html.unescape(a.get("data-text") or "")  # attribute is double-escaped
        m = re.search(r"Status:\s*<span[^>]*class=\"?unit_(\w+)\"?[^>]*>([^<]*)<", info)
        status_text = m.group(2).strip() if m else ""
        lines = re.sub(r"<br\s*/?>", "\n", info)
        lines = re.sub(r"<[^>]+>", "", lines)
        details = [l.strip() for l in lines.split("\n")
                   if l.strip() and not l.strip().startswith("Status:")]
        key = title if title not in self.items else f"{title} [{a.get('id')}]"
        self.items[key] = {
            "status_class": status_class,
            "status_text": status_text,
            "details": details,
        }


def parse(page: str) -> dict:
    p = _ItemParser()
    p.feed(page)
    return p.items


def category(item: dict) -> str:
    c, t = item["status_class"].lower(), item["status_text"].lower()
    if c == "occupied" or t == "vermietet":
        return "rented"
    if c == "reserved" or t == "reserviert":
        return "reserved"
    return "available"  # frei / free / anything new


def summary_line(title: str, item: dict) -> str:
    text = " ".join(item["details"])
    parts = [title]
    m = re.search(r"Größe:\s*([\d.,]+)", text)
    if m:
        parts.append(f"{m.group(1)} m²")
    rent = re.search(r"Kaltmiete:\s*([\d.,]+)", text)
    extra = re.search(r"Nebenkosten:\s*([\d.,]+)", text)
    if rent:
        parts.append(f"{rent.group(1)} €" + (f" + {extra.group(1)} €" if extra else ""))
    return " – ".join(parts)


def counts(items: dict) -> dict:
    c = {"rented": 0, "reserved": 0, "available": 0}
    for it in items.values():
        c[category(it)] += 1
    return c


# ---------------------------------------------------------------- io

def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
        "Accept-Language": "de-DE,de;q=0.9",
    })
    last = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8", errors="replace")
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt == 0:
                time.sleep(10)
    raise last


def load_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(path: str, state: dict) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1, sort_keys=True)


def send_mail(subject: str, body: str) -> None:
    user = os.environ.get("EMAIL_USER")
    pw = os.environ.get("EMAIL_APP_PASSWORD")
    to = os.environ.get("EMAIL_TO") or user
    if not user or not pw:
        raise RuntimeError("EMAIL_USER / EMAIL_APP_PASSWORD not set")
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = formataddr(("notes-sync", user))
    msg["To"] = to
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
        s.login(user, pw.replace(" ", ""))
        s.send_message(msg)


def gh_output(**kv) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            for k, v in kv.items():
                f.write(f"{k}={v}\n")


# ---------------------------------------------------------------- logic

LABEL = {"rented": "vermietet", "reserved": "reserviert", "available": "FREI"}


def describe(item: dict) -> str:
    return item["status_text"] or item["status_class"] or "?"


def diff(old_items: dict, new_items: dict):
    urgent, fyi = [], []
    for key, new in new_items.items():
        old = old_items.get(key)
        new_cat = category(new)
        if old is None:
            line = f"NEU: {summary_line(key, new)}  [{describe(new)}]"
            (urgent if new_cat == "available" else fyi).append((key, new, line))
            continue
        old_cat = category(old)
        if old_cat != new_cat:
            line = f"{summary_line(key, new)}: {describe(old)} → {describe(new)}"
            (urgent if new_cat == "available" else fyi).append((key, new, line))
    for key in old_items.keys() - new_items.keys():
        fyi.append((key, old_items[key], f"ENTFERNT: {key}"))
    return urgent, fyi


def build_change_mail(urgent, fyi, url, c):
    if urgent:
        if len(urgent) == 1:
            subject = f"🟢 FREI: {summary_line(urgent[0][0], urgent[0][1])}"
        else:
            subject = f"🟢 FREI: {len(urgent)} Apartments ({', '.join(k for k, _, _ in urgent)})"
    else:
        subject = f"ℹ️ Statusänderung: {len(fyi)} Apartment(s)"
    body = []
    if urgent:
        body.append("JETZT FREI – schnell sein!\n")
        for key, item, line in urgent:
            body.append(f"• {line}")
            body.extend(f"    {d}" for d in item["details"])
            body.append("")
    if fyi:
        body.append("Weitere Änderungen:")
        body.extend(f"• {line}" for _, _, line in fyi)
        body.append("")
    body.append(f"Stand: {c['rented']} vermietet, {c['reserved']} reserviert, {c['available']} frei")
    body.append(url)
    return subject, "\n".join(body)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="parse + print, no mail, no state write")
    ap.add_argument("--test-email", action="store_true", help="send a test mail and exit")
    ap.add_argument("--html", help="read page from local file instead of fetching")
    ap.add_argument("--verbose", action="store_true", help="print details (local use only)")
    args = ap.parse_args()

    if args.test_email:
        send_mail("✅ notes-sync Testmail", "Wenn du das liest, funktioniert der Mailversand.")
        print("test mail sent")
        return 0

    url = os.environ.get("TARGET_URL", "")
    state_path = os.environ.get("STATE_FILE", "state.json")
    state = load_state(state_path)
    before = json.dumps(state, sort_keys=True)
    now = datetime.now(timezone.utc)
    mails = []  # (subject, body)

    # ---- fetch + parse
    error = None
    items = {}
    try:
        if args.html:
            with open(args.html, encoding="utf-8") as f:
                page = f.read()
        else:
            if not url:
                raise RuntimeError("TARGET_URL not set")
            page = fetch(url)
        items = parse(page)
        if len(items) < MIN_ITEMS:
            raise RuntimeError(f"only {len(items)} items parsed")
    except Exception as e:  # noqa: BLE001
        error = e

    if args.dry_run:
        if error:
            print(f"error: {error}")
            return 1
        c = counts(items)
        print(f"{len(items)} items: {c}")
        for key, it in items.items():
            if category(it) != "rented" or args.verbose:
                print(f"  [{category(it)}] {summary_line(key, it)}  ({describe(it)})")
        urgent, fyi = diff(state.get("items", {}), items) if state.get("items") else ([], [])
        print(f"vs saved state: {len(urgent)} urgent, {len(fyi)} fyi")
        for _, _, line in urgent + fyi:
            print(f"  {line}")
        return 0

    # ---- failure handling
    if error:
        state["fail_count"] = state.get("fail_count", 0) + 1
        print(f"run failed ({state['fail_count']} in a row)")
        if state["fail_count"] >= FAIL_LIMIT and not state.get("broken_notified"):
            mails.append(("⚠️ notes-sync: Check schlägt fehl",
                          f"Der Check ist {state['fail_count']}x hintereinander fehlgeschlagen.\n"
                          f"Fehler: {error}\n\nEvtl. hat sich die Webseite geändert.\n{url}"))
            state["broken_notified"] = True
    else:
        if state.get("broken_notified"):
            mails.append(("✅ notes-sync: läuft wieder", "Der Check funktioniert wieder."))
        state["fail_count"] = 0
        state["broken_notified"] = False

        c = counts(items)
        old_items = state.get("items")
        if not old_items:
            mails.append(("✅ notes-sync gestartet",
                          f"Überwachung aktiv. Aktueller Stand:\n"
                          f"{c['rented']} vermietet, {c['reserved']} reserviert, {c['available']} frei\n\n"
                          + "\n".join(f"• [{LABEL[category(it)]}] {summary_line(k, it)}"
                                      for k, it in items.items() if category(it) != "rented")
                          + f"\n\nDu bekommst eine Mail, sobald sich ein Status ändert.\n{url}"))
            state["last_heartbeat"] = now.isoformat()
        else:
            urgent, fyi = diff(old_items, items)
            if urgent or fyi:
                mails.append(build_change_mail(urgent, fyi, url, c))
            print(f"ok, {len(urgent) + len(fyi)} changes")
        state["items"] = items

        last_hb = state.get("last_heartbeat")
        if last_hb and now - datetime.fromisoformat(last_hb) >= timedelta(days=HEARTBEAT_DAYS):
            mails.append(("💤 notes-sync Wochenbericht: läuft",
                          f"Alles ok, keine Sorge.\n"
                          f"{c['rented']} vermietet, {c['reserved']} reserviert, {c['available']} frei\n{url}"))
            state["last_heartbeat"] = now.isoformat()
            with open(KEEPALIVE_FILE, "w", encoding="utf-8") as f:
                f.write(now.strftime("%Y-%m-%d") + "\n")
            gh_output(keepalive_changed="true")

    # ---- send, then persist (if sending fails, state is not saved so the change is retried)
    for subject, body in mails:
        try:
            send_mail(subject, body)
        except Exception as e:  # noqa: BLE001
            print(f"mail failed: {type(e).__name__}")
            return 1
    if mails:
        print(f"{len(mails)} mail(s) sent")

    if json.dumps(state, sort_keys=True) != before:
        save_state(state_path, state)
        gh_output(state_changed="true")
    return 0


if __name__ == "__main__":
    sys.exit(main())
