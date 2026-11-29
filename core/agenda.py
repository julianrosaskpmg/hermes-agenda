"""Agenda core: the agent's own running todo list, shared by every agent adapter.

Open items live in <data dir>/open.json. Ticked or dropped items move to <data dir>/archive.jsonl
(append-only, searchable) so nothing is lost. seen.json remembers what each chat was last shown.

Adapters (Hermes plugin, bin/agenda for Claude Code / Codex / Antigravity / OpenCode / Pi) call
configure() with three things: where the data lives, how to read a setting, and how to set and
cancel alarms. Everything else (the tool, the per-turn due list) is the same for all of them.
Stdlib only.
"""
import contextlib, fcntl, hashlib, json, os, re, secrets, time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

SOFT_CAP = 15
TEXT_MAX, CONTEXT_MAX = 120, 300  # chars per item; enforced on add/edit
DETAIL_HOURS = 48  # `agenda list`: items due this soon show their context line
INJECT_HOURS = 24  # per-turn view: only items due within this window (or overdue)
INJECT_MAX = 5     # and at most this many; the rest are a count
FULL_EVERY = 3600  # re-show the full due list at least hourly per chat, else only when it changes


class NoAlarms:
    """Alarms for hosts that can't wake the user. set() explains why; cancel() does nothing."""
    def set(self, when, prompt):
        return None, "reminder not set: this agent has no alarms; the item still comes up when due"

    def cancel(self, wid):
        pass


_data_dir = lambda: Path(os.path.expanduser("~/.hermes")) / "agenda"
_get_setting = lambda key: None
_alarms = NoAlarms()


def configure(data_dir=None, setting=None, alarms=None):
    """data_dir: callable -> Path (resolved per call). setting: callable(key) -> value or None.
    alarms: object with set(when: datetime, prompt: str) -> (id | None, note) and cancel(id)."""
    global _data_dir, _get_setting, _alarms
    _data_dir = data_dir or _data_dir
    _get_setting = setting or _get_setting
    _alarms = alarms or _alarms


def _dir():
    return _data_dir()


def _open_f():
    return _dir() / "open.json"


def _archive_f():
    return _dir() / "archive.jsonl"


def _seen_f():
    return _dir() / "seen.json"


@contextlib.contextmanager
def _lock():
    """Serialize read-modify-write of the store: several agents may share it."""
    _dir().mkdir(parents=True, exist_ok=True)
    with open(_dir() / ".lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def setting(key, default):
    try:
        v = _get_setting(key)
    except Exception:
        v = None
    return default if v in (None, "") else v


def _user():
    return setting("user_name", "the user")


def _tz():
    try:
        return ZoneInfo(setting("timezone", "")) if setting("timezone", "") else datetime.now().astimezone().tzinfo
    except Exception:
        return datetime.now().astimezone().tzinfo


def _now():
    return datetime.now(_tz())


def _parse_when(s):
    """'+30m' '+2h' '+3d', 'HH:MM' (next), 'YYYY-MM-DD', 'YYYY-MM-DD HH:MM' -> aware datetime."""
    s, now = (s or "").strip(), _now()
    low = s.lower()
    if low == "today":
        return now.replace(hour=23, minute=59, second=0, microsecond=0)
    if low == "tomorrow":
        return (now + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
    if low == "this week":
        return (now + timedelta(days=6 - now.weekday())).replace(hour=18, minute=0, second=0, microsecond=0)
    if low == "next week":
        return (now + timedelta(days=7 - now.weekday())).replace(hour=10, minute=0, second=0, microsecond=0)
    m = re.fullmatch(r"\+(\d+)([mhd])", s)
    if m:
        unit = {"m": "minutes", "h": "hours", "d": "days"}[m[2]]
        return now + timedelta(**{unit: int(m[1])})
    if re.fullmatch(r"\d{1,2}:\d{2}", s):
        h, mi = map(int, s.split(":"))
        t = now.replace(hour=h, minute=mi, second=0, microsecond=0)
        return t if t > now else t + timedelta(days=1)
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            t = datetime.strptime(s, fmt).replace(tzinfo=_tz())
            return t.replace(hour=10) if fmt == "%Y-%m-%d" else t
        except ValueError:
            pass
    raise ValueError(f"can't read time {s!r}; use today, tomorrow, this week, next week, +2h, 14:30, 2026-11-20 or 2026-11-20 14:30")


def _rel(t, now):
    days = (t.date() - now.date()).days
    if t < now:
        return "OVERDUE"
    return {0: "today", 1: "tomorrow"}.get(days, f"in {days}d")


def _fmt(iso):
    t = datetime.fromisoformat(iso).astimezone(_tz())
    return t.strftime("%a %d %b %H:%M")


def _load():
    try:
        return json.loads(_open_f().read_text())
    except Exception:
        return []


def _save(items):
    f = _open_f()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, indent=1, ensure_ascii=False))
    os.replace(tmp, f)


def _cancel(item):
    if item.get("wake_id"):
        try:
            _alarms.cancel(item.pop("wake_id"))
        except Exception:
            pass


def _set_alarm(item, when, why):
    """Set the item's alarm; returns a note for the model when no alarm could be set."""
    _cancel(item)
    try:
        wid, note = _alarms.set(when, f"Agenda [{item['id']}] {why}: {item['text']}. "
                                      f"Check it, then act or message {_user()}; update the agenda.")
    except Exception:
        wid, note = None, "reminder not set: the reminder backend failed"
    if wid:
        item["wake_id"] = wid
    return note or ""


def _render(items, now, budget=None):
    """Open items, soonest first. Context lines only for items due within DETAIL_HOURS.
    With a token budget (~4 chars/token), stop early and count what's left."""
    far = datetime.max.replace(tzinfo=_tz())
    key = lambda i: (datetime.fromisoformat(i["when"]) if i.get("when") else far, i["created"])
    live = [i for i in sorted(items, key=key)
            if not (i.get("snooze_until") and datetime.fromisoformat(i["snooze_until"]) > now)]
    hidden = len(items) - len(live)
    head = f"[agenda] {len(live)} open"
    head += f", {hidden} snoozed" if hidden else ""
    if len(live) > SOFT_CAP:
        head += f". Over {SOFT_CAP}: tick, drop or merge stale items"
    due = sum(1 for i in live if i.get("when") and datetime.fromisoformat(i["when"]) <= now)
    head += " (tool `agenda`: add/done/drop/snooze/edit/list/search; keep it true)"
    if due:
        head += (f". {due} due: raise ONE at a natural break (task just finished, or a casual message), never mid-task;"
                 " if they defer, snooze it: 'later' = +2h, 'tomorrow' = tomorrow, or the time they name")
    head += ":"
    lines, used, left = [head], len(head), 0
    limit = budget * 4 if budget else None
    for n, it in enumerate(live):
        tag = "you" if it["owner"] == "me" else _user()
        w = it.get("when")
        wt = datetime.fromisoformat(w) if w else None
        when = f"{_rel(wt, now)}, {_fmt(w)}" if w else "NO DATE: set one"
        line = f"- [{it['id']}] {when} | {tag}: {it['text']}"
        if not budget or (wt and (wt - now).total_seconds() < DETAIL_HOURS * 3600):
            ctx = it.get("context") or "no context: add why/source/next step"
            line += f"\n    {ctx} (added {_fmt(it['created'])})"
        if limit and used + len(line) > limit:
            left = len(live) - n
            break
        lines.append(line)
        used += len(line) + 1
    if left:
        lines.append(f"+{left} later item(s) not shown: `agenda list` for all")
    return "\n".join(lines)


def _render_due(items, now, budget):
    """Per-turn view: only what's due within INJECT_HOURS (max INJECT_MAX), one line each,
    context only for overdue/due-now items. Nothing due -> None."""
    live = [i for i in items if not (i.get("snooze_until") and datetime.fromisoformat(i["snooze_until"]) > now)]
    due = sorted((i for i in live if i.get("when") and
                  (datetime.fromisoformat(i["when"]) - now).total_seconds() < INJECT_HOURS * 3600),
                 key=lambda i: i["when"])
    if not due:
        return None
    head = (f"[agenda] {len(due)} due within {INJECT_HOURS}h of {len(live)} open "
            "(tool `agenda`; `list` for the rest). Raise ONE at a natural break, never mid-task; "
            "'later' = snooze +2h:")
    lines, limit = [head], budget * 4
    for n, it in enumerate(due[:INJECT_MAX]):
        wt = datetime.fromisoformat(it["when"])
        tag = "you" if it["owner"] == "me" else _user()
        line = f"- [{it['id']}] {_rel(wt, now)}, {_fmt(it['when'])} | {tag}: {it['text']}"
        if wt <= now:
            line += f"\n    {it.get('context', '')}"
        if sum(len(l) + 1 for l in lines) + len(line) > limit:
            break
        lines.append(line)
    more = len(due) - (len(lines) - 1)
    if more > 0:
        lines.append(f"+{more} more due: `agenda list`")
    return "\n".join(lines)


def due_now(session_id=None, first_turn=False):
    """The per-turn due list. Returns (text, fresh) or (None, False) when nothing is due.
    With a session_id, fresh is False when this chat already saw the same list within the hour,
    and text is then a one-line "unchanged" reminder. Without one, the full list, always fresh."""
    items = _load()
    body = _render_due(items, _now(), budget=int(setting("max_tokens", 300))) if items else None
    if not body:
        return None, False
    if not session_id:
        return body, True
    sid, h = str(session_id), hashlib.sha1(body.encode()).hexdigest()[:10]
    try:
        seen = json.loads(_seen_f().read_text())
    except Exception:
        seen = {}
    prev = seen.get(sid, {})
    if not (first_turn or prev.get("h") != h or time.time() - prev.get("t", 0) > FULL_EVERY):
        return body.split(" (tool", 1)[0] + ", unchanged since last shown.", False
    seen[sid] = {"h": h, "t": time.time()}
    seen = dict(sorted(seen.items(), key=lambda kv: kv[1]["t"])[-200:])
    _dir().mkdir(parents=True, exist_ok=True)
    _seen_f().write_text(json.dumps(seen))
    return body, True


def _log(it, action, detail=""):
    it.setdefault("history", []).append([_now().isoformat(timespec="minutes"), action, detail])


def _archive(it, status, note):
    it.update(status=status, closed=_now().isoformat(timespec="minutes"), note=note or "")
    _log(it, status, note or "")
    _cancel(it)
    _dir().mkdir(parents=True, exist_ok=True)
    with _archive_f().open("a") as f:
        f.write(json.dumps(it, ensure_ascii=False) + "\n")


def _too_long(args):
    if len(args.get("text") or "") > TEXT_MAX:
        return f"error: text over {TEXT_MAX} chars; shorten it (detail goes in context)"
    if len(args.get("context") or "") > CONTEXT_MAX:
        return f"error: context over {CONTEXT_MAX} chars; keep why/source/next step only"


def handle(args, **_):
    """The `agenda` tool. Returns a short text result for the model."""
    with _lock():
        return _handle(args)


def _handle(args):
    a = args.get("action")
    items, now = _load(), _now()
    find = lambda i: next((x for x in items if x["id"] == i), None)
    try:
        if a == "list":
            if not items:
                return "agenda empty"
            sn = [f"- [{i['id']}] snoozed until {_fmt(i['snooze_until'])} | {i['text']}"
                  for i in items if i.get("snooze_until") and datetime.fromisoformat(i["snooze_until"]) > now]
            return _render(items, now) + ("\nSnoozed:\n" + "\n".join(sn) if sn else "")
        if a in ("add", "edit") and _too_long(args):
            return _too_long(args)
        if a == "add":
            if not (args.get("text") and args.get("when") and args.get("context")):
                return "error: add needs `text`, `when` (today/tomorrow/this week/date/time) and `context` (why it matters, where it came from, next step)"
            it = {"id": secrets.token_hex(2), "text": args["text"].strip(), "owner": args.get("owner", "me"),
                  "created": now.isoformat(timespec="minutes"),
                  "when": _parse_when(args["when"]).isoformat(timespec="minutes"),
                  "context": args["context"].strip()}
            _log(it, "added", f"when {_fmt(it['when'])}")
            note = _set_alarm(it, _parse_when(args["remind_at"]), "reminder") if args.get("remind_at") else ""
            items.append(it)
            _save(items)
            return f"added [{it['id']}]" + (f", wake {it.get('wake_id')}" if it.get("wake_id") else "") + (f"; {note}" if note else "")
        if a in ("done", "drop"):
            it = find(args.get("id"))
            if not it:
                return f"no open item {args.get('id')!r}"
            items.remove(it)
            _archive(it, "done" if a == "done" else "dropped", args.get("note"))
            _save(items)
            return f"{a} [{it['id']}] archived"
        if a == "snooze":
            it = find(args.get("id"))
            if not it:
                return f"no open item {args.get('id')!r}"
            t = _parse_when(args.get("until") or "+2h")
            it["snooze_until"] = t.isoformat(timespec="minutes")
            _log(it, "snoozed", f"until {_fmt(it['snooze_until'])}")
            if not args.get("keep_wake"):
                _cancel(it)
            _save(items)
            return f"snoozed [{it['id']}] until {_fmt(it['snooze_until'])}"
        if a == "edit":
            it = find(args.get("id"))
            if not it:
                return f"no open item {args.get('id')!r}"
            for k in ("text", "owner", "context"):
                if args.get(k):
                    it[k] = args[k]
            if args.get("when"):
                it["when"] = _parse_when(args["when"]).isoformat(timespec="minutes")
            note = _set_alarm(it, _parse_when(args["remind_at"]), "reminder") if args.get("remind_at") else ""
            _log(it, "edited", ", ".join(k for k in ("text", "owner", "context", "when", "remind_at") if args.get(k)))
            _save(items)
            return f"edited [{it['id']}]" + (f"; {note}" if note else "")
        if a == "search":
            q, out = (args.get("query") or "").lower(), []
            if _archive_f().exists():
                for line in _archive_f().read_text().splitlines():
                    if q in line.lower():
                        r = json.loads(line)
                        hist = "; ".join(f"{_fmt(t)} {a}{' ' + d if d else ''}" for t, a, d in r.get("history", []))
                        out.append(f"[{r['id']}] {r['status']}: {r['text']}\n    {hist or 'added ' + _fmt(r['created'])}" + (f"\n    outcome: {r['note']}" if r.get("note") else ""))
            return "\n".join(out[-20:]) or "no archived match"
        return "unknown action"
    except (KeyError, ValueError) as e:
        return f"error: {e}"


SCHEMA = {
    "name": "agenda",
    "description": (
        "Your running todo list. Items due within 24h are shown to you each turn; `list` shows the rest. Add anything you owe the user or are waiting on them for. "
        "Every item needs `when` (today, tomorrow, this week, a date or a time: when it must happen or be looked at) "
        "and `context` (why it matters, where it came from, the next step). Items are raised in conversation when due, not by alarms. Security alerts (sign-ins, password or recovery changes) and money at risk are never agenda items: tell the user right away. "
        "Use remind_at ONLY for hard deadlines that must fire even if the user is silent (flight check-in, a renewal cutoff, a timed job of yours). "
        "Snooze hides an item until a time; it comes back into this list then, with no alarm. If the user defers: 'later' = +2h, 'tomorrow' only if they say it, else the time they name. "
        "Tick (done) or drop items the moment they resolve, with a short note; they move to a searchable archive. "
        "Keep it under 15 open: merge or drop stale items. Times: today, tomorrow, this week, next week, +2h, 14:30, 2026-11-20, 2026-11-20 14:30."
    ),
    "parameters": {"type": "object", "properties": {
        "action": {"type": "string", "enum": ["list", "add", "done", "drop", "snooze", "edit", "search"]},
        "id": {"type": "string", "description": "item id for done/drop/snooze/edit"},
        "text": {"type": "string", "description": "one line: what, and the next step"},
        "owner": {"type": "string", "enum": ["me", "user"], "description": "who has the next move (default me)"},
        "when": {"type": "string", "description": "required on add: when it must happen or be looked at"},
        "context": {"type": "string", "description": "required on add: why it matters, source, next step (1-2 lines)"},
        "remind_at": {"type": "string", "description": "hard deadlines only: schedules an alarm that fires even if the user is silent"},
        "until": {"type": "string", "description": "snooze: hide until this time (default +2h); no alarm"},
        "note": {"type": "string", "description": "done/drop: outcome, kept in the archive"},
        "query": {"type": "string", "description": "search: text to find in the archive"},
    }, "required": ["action"]},
}
