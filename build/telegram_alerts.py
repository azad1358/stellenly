"""Personal Telegram job alerts: send every subscriber the new jobs that match their own search.

Runs after each deploy (deploy-website.yml), so the "Details" links to the job pages already work. People set up
their search in the bot (supabase/functions/telegram-bot); this script only delivers. Per subscriber:
  - due?  "instant" every run, "daily" if the last jobs went out 20+ hours ago, "weekly" 6 days 20 hours;
  - the jobs first seen since their last message (tg_search), newest first, one message each with "Apply" and
    "Details" buttons (same format as jobMessage in the bot), at most MAX_JOBS, then a "see all" link;
  - someone who blocked the bot is deleted.
Messages go out round-robin across chats (Telegram allows ~30 a second overall, ~1 a second per chat).

    SUPABASE_URL=... SUPABASE_SERVICE_ROLE_KEY=... TELEGRAM_BOT_TOKEN=... python build/telegram_alerts.py [--dry-run]
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import time
from html import escape
from urllib.parse import urlencode

import requests

SITE_URL = (os.environ.get("SITE_URL") or "https://www.stellenly.com").rstrip("/")
MAX_JOBS = 10
WAIT = {"instant": dt.timedelta(0), "daily": dt.timedelta(hours=20), "weekly": dt.timedelta(days=6, hours=20)}
GERMAN = {"not_required": "🇬🇧 No German needed", "nice_to_have": "🇩🇪 German nice to have",
          "required": "🇩🇪 German required", "not_mentioned": "🇬🇧 German not mentioned"}
MODES = {"remote_de": "Remote (Germany)", "remote_eu": "Remote (EU)", "hybrid": "Hybrid", "onsite": "On-site"}
LIST_KEYS, BOOL_KEYS = ("tags", "german", "remote", "seniority"), ("salary", "visa", "reloc", "direct", "desc")


def esc(s) -> str:
    return escape(str(s or ""), quote=True).replace("&#x27;", "'")


def excerpt(text: str, n: int = 450) -> str:
    t = re.sub(r"\n\s+", "\n", re.sub(r"[ \t]+", " ", (text or "").replace("\r", ""))).strip()
    if len(t) <= n:
        return t
    cut = t[:n]
    return cut[:max(cut.rfind(" "), n - 40)].rstrip() + "…"


def k(n: float) -> str:
    return f"€{round(n / 1000)}k"


def job_message(j: dict) -> tuple[str, dict]:
    """Same text and buttons as jobMessage() in supabase/functions/telegram-bot/index.ts."""
    place = " · ".join(x for x in (j.get("city") or "Germany", MODES.get(j.get("remote_type"))) if x)
    pay = ""
    if j.get("salary_min"):
        top = j.get("salary_max")
        pay = f"💶 {k(j['salary_min'])}" + (f"–{k(top)}" if top and top != j["salary_min"] else "")
    facts = " · ".join(x for x in (GERMAN.get(j.get("german_level")), pay, j.get("visa_sponsorship") and "🛂 Visa sponsorship",
                                   j.get("relocation") and "📦 Relocation help") if x)
    lines = [f"💼 <b>{esc(j['title'])}</b>", f"🏢 {esc(j['company'])} · 📍 {esc(place)}", facts, "", esc(excerpt(j.get("snippet")))]
    text = "\n".join(x for i, x in enumerate(lines) if x or i == 3)
    return text, {"inline_keyboard": [[{"text": "Apply ↗", "url": j["url"]},
                                       {"text": "Details on Stellenly", "url": f"{SITE_URL}/job/{j['id']}.html"}]]}


def search_url(f: dict) -> str:
    p = {}
    for key, v in f.items():
        if key in LIST_KEYS:
            if v:
                p[key] = ",".join(v)
        elif key in BOOL_KEYS:
            if v:
                p[key] = "1"
        elif v:
            p[key] = str(v)
    return f"{SITE_URL}/" + (f"?{urlencode(p)}" if p else "")


def ts(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


class Db:
    def __init__(self) -> None:
        self.url = os.environ["SUPABASE_URL"].rstrip("/") + "/rest/v1/"
        key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
        self.h = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    def call(self, method: str, path: str, **kw):
        r = requests.request(method, self.url + path, headers=self.h, timeout=60, **kw)
        r.raise_for_status()
        return r.json() if r.text else None


def send(token: str, chat: int, text: str, markup: dict | None) -> str:
    """'ok', 'gone' (blocked the bot / chat deleted) or 'error'."""
    body = {"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if markup:
        body["reply_markup"] = markup
    for _ in range(4):
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json=body, timeout=30)
        if r.ok:
            return "ok"
        if r.status_code == 429:
            time.sleep(int(r.json().get("parameters", {}).get("retry_after", 5)) + 1)
            continue
        if r.status_code == 403 or (r.status_code == 400 and "chat not found" in r.text):
            return "gone"
        print(f"  ! chat {chat}: HTTP {r.status_code} {r.text[:200]}")
        return "error"
    return "error"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="print the messages, send nothing, change nothing")
    args = ap.parse_args()
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token or not os.environ.get("SUPABASE_SERVICE_ROLE_KEY"):
        print("Telegram alerts: TELEGRAM_BOT_TOKEN or SUPABASE_SERVICE_ROLE_KEY not set, skipped")
        return
    db, start = Db(), dt.datetime.now(dt.timezone.utc)
    subs = db.call("GET", "tg_subscribers", params={"paused": "eq.false", "select": "chat_id,filters,frequency,last_sent_at"})
    due = [s for s in subs if start - ts(s["last_sent_at"]) >= WAIT.get(s["frequency"], WAIT["daily"])]

    queues: dict[int, list[tuple[str, dict | None]]] = {}
    for s in due:
        res = db.call("POST", "rpc/tg_search", json={"p_filters": s["filters"], "p_since": s["last_sent_at"], "p_limit": MAX_JOBS})
        if not res["items"]:
            continue  # nothing new: keep last_sent_at, so these jobs still count as new next time
        msgs = [job_message(j) for j in res["items"]]
        if res["new"] > len(msgs):
            msgs.append((f"…and {res['new'] - len(msgs)} more new jobs for your search: "
                         f'<a href="{esc(search_url(s["filters"]))}">see all on Stellenly</a>. /settings to change it.', None))
        queues[s["chat_id"]] = msgs
    print(f"Telegram alerts: {len(subs)} active subscribers, {len(due)} due, {len(queues)} with new jobs, "
          f"{sum(map(len, queues.values()))} messages")
    if args.dry_run:
        for chat, msgs in queues.items():
            print(f"\n== chat {chat}")
            for text, _ in msgs:
                print(text + "\n--")
        return

    status: dict[int, str] = {chat: "ok" for chat in queues}
    for i in range(max(map(len, queues.values()), default=0)):  # round-robin: message i to every chat in turn
        for chat, msgs in queues.items():
            if i < len(msgs) and status[chat] == "ok":
                status[chat] = send(token, chat, *msgs[i])
                time.sleep(0.05)
    sent, gone = [c for c, v in status.items() if v == "ok"], [c for c, v in status.items() if v == "gone"]
    for chat in sent:
        db.call("PATCH", "tg_subscribers", params={"chat_id": f"eq.{chat}"}, json={"last_sent_at": start.isoformat()})
    for chat in gone:
        db.call("DELETE", "tg_subscribers", params={"chat_id": f"eq.{chat}"})
    print(f"Telegram alerts: sent to {len(sent)} chats, {len(gone)} blocked the bot (deleted), "
          f"{len(status) - len(sent) - len(gone)} failed (retried next run)")


if __name__ == "__main__":
    main()
