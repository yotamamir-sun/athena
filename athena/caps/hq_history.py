"""HQ-HISTORY: every past HQ conversation, kept in the state dir as what was said, so a rotation never loses one.

A rotation ends HQ's conversation. Claude Code keeps its transcript only for `cleanupPeriodDays` (30 unless set), and
scrollback goes with the window. So each conversation is copied into `hq-history/<session>.json` as its turns: what the
human said, what HQ answered, and the messages other sessions sent it (the watch, workers, doctor). Tool calls, tool results,
thinking and subagents' reports are left out. `index.json` beside them is the listing, rebuilt from the copies when lost.

A copy is written when `athena hq rotate` ends a conversation, with the handoff it left (`handoffs/<session>.md`). Any HQ
transcript still on disk that has no copy, or has grown since its copy, is copied by `scan`, which the listing, `show` and the
dashboard run first, so conversations from before this existed are found too. A transcript is HQ's when its head names
config's HQ name as its agent name. The conversation HQ runs now is never copied: it is read from its transcript as it is.

`athena hq history`, `athena hq show <n|id>` and `athena hq resume <n|id>` are hq's verbs (caps/hq.py); the dashboard's
History page (`/hq`) reads the same functions. Numbers count back from now: 0 is the running HQ, 1 the one before it.
"""
import json
import re
import shlex
import time
import uuid
from datetime import datetime
from pathlib import Path

from athena.cli import UserError
from athena.kernel import agents, config, store

SUMMARY = "every past HQ conversation, kept past Claude Code's cleanup: listed, read, searched and resumed"
FOLDER = "hq-history"
HEAD_BYTES = 1 << 16  # a transcript names its agent in its first lines
FIRST_CHARS = 160
SNIPPET = 90
FORMAT = 2  # how `turns` reads a transcript: a copy made by an older reading is made again while its transcript is on disk

_SESSION = re.compile(r"^[0-9A-Za-z-]{6,64}$")
_CROSS = re.compile(r'<cross-session-message\b([^>]*)>\n?(.*?)\n?</cross-session-message>', re.S)
_FROM = re.compile(r'\bfrom-name="([^"]*)"')
_BASH_IN = re.compile(r"^<bash-input>(.*)</bash-input>$", re.S)
_COMMAND = re.compile(r"<command-name>(.*?)</command-name>.*?(?:<command-args>(.*?)</command-args>)?", re.S)
_NOISE = ("<task-notification>", "<bash-stdout>", "<bash-stderr>", "<local-command-stdout>", "<local-command-stderr>",
          "<local-command-caveat>", "<system-reminder>", "<command-message>", "[Request interrupted", "Caveat: ")
_INBOUND = "Another Claude session sent a message:"


def commands():
    return {}  # its verbs are hq's: `athena hq history`, `show`, `resume`


def _root(root=None) -> Path:
    return Path(root) if root else store.state_dir()


def folder(root=None) -> Path:
    path = _root(root) / FOLDER
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def _write(path, data):
    store.write_json(path, data, mode=0o600)  # a conversation holds what the human pasted into it: never readable by others


# Reading a transcript

def _ts(entry) -> float:
    raw = entry.get("timestamp")
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp() if raw else 0.0
    except ValueError:
        return 0.0


def _texts(content) -> list:
    if isinstance(content, str):
        return [content]
    return [p.get("text") or "" for p in content or [] if isinstance(p, dict) and p.get("type") == "text"]


def _inbound(text) -> list:
    """(sender, words) for each message another session sent: the watch, a worker, doctor or athena's CLI."""
    return [((_FROM.search(attrs) or [None, "another session"])[1], body.strip()) for attrs, body in _CROSS.findall(text)]


def _human(text):
    """What the human typed, as they would have typed it, or None for what Claude Code wrote into the turn itself."""
    text = text.strip()
    if not text or text.startswith(_NOISE):
        return None
    ran = _BASH_IN.match(text)
    if ran:
        return f"! {ran.group(1).strip()}"
    if text.startswith("<command-name>"):
        found = _COMMAND.search(text)
        return " ".join(part.strip() for part in found.groups() if part and part.strip()) if found else None
    return text


def _entries(path) -> list:
    out = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict):
                    out.append(entry)
    except OSError:
        return []
    return out


def _on_path(entries) -> list:
    """The entries of the conversation as it went on: a transcript is a tree, and a message the human edited and sent again leaves
    its first try, and whatever answered it, on a branch nobody continued. Walked from the newest entry back by parentUuid (across
    a compaction by logicalParentUuid); an entry with no uuid stays. A chain that breaks before reaching back keeps everything."""
    by_id = {e["uuid"]: e for e in entries if e.get("uuid")}
    leaf = next((e for e in reversed(entries) if e.get("uuid") and not e.get("isSidechain")), None)
    path, at = set(), leaf
    while at is not None and at["uuid"] not in path:
        path.add(at["uuid"])
        parent = at.get("parentUuid") or at.get("logicalParentUuid")
        at = by_id.get(parent) if parent else None
        if parent and at is None:
            return entries  # its parent is not in this file: never drop what can't be placed
    return [e for e in entries if not e.get("uuid") or e["uuid"] in path]


def turns(path) -> list:
    """The conversation in a transcript, oldest first: {ts, who: you|hq|from, text}, and `from` for a message's sender. HQ's text
    blocks in a row make one turn. A message queued while HQ was busy is in the transcript twice (queued, then delivered), so it
    is kept once."""
    out, seen = [], set()

    def add(ts, who, text, sender=None):
        key = (who, sender, text)
        if who == "from" and key in seen:
            return
        seen.add(key)
        if who == "hq" and out and out[-1]["who"] == "hq":
            out[-1]["text"] += "\n\n" + text
            return
        turn = {"ts": ts, "who": who, "text": text}
        if sender:
            turn["from"] = sender
        out.append(turn)

    for entry in _on_path(_entries(path)):
        if entry.get("isSidechain") or entry.get("isApiErrorMessage"):
            continue
        kind = entry.get("type")
        if kind == "attachment":
            prompt = (entry.get("attachment") or {}).get("prompt")
            if (entry.get("attachment") or {}).get("type") == "queued_command" and isinstance(prompt, str):
                for sender, words in _inbound(prompt):
                    add(_ts(entry), "from", words, sender)
            continue
        if kind not in ("user", "assistant"):
            continue
        content = (entry.get("message") or {}).get("content")
        for text in _texts(content):
            if kind == "assistant":
                if text.strip():
                    add(_ts(entry), "hq", text.strip())
            elif _INBOUND in text or "<cross-session-message" in text:
                for sender, words in _inbound(text):
                    add(_ts(entry), "from", words, sender)
            elif not entry.get("isMeta"):
                said = _human(text)
                if said:
                    add(_ts(entry), "you", said)
    return out


def is_hq(path, name=None) -> bool:
    """Whether a transcript is an HQ conversation: its head names HQ as its agent. A session `hq resume` started is named apart."""
    want = name or config.hq_name()
    try:
        with open(path, "rb") as f:
            head = f.read(HEAD_BYTES).decode(errors="replace")
    except OSError:
        return False
    for line in head.splitlines():
        if '"agent-name"' not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("type") == "agent-name":
            return entry.get("agentName") == want
    return False


def _meta(session, said, **extra) -> dict:
    you = [t for t in said if t["who"] == "you"]
    first = (you or [t for t in said if t["who"] == "hq"] or [{"text": ""}])[0]["text"]
    first = " ".join(first.split())
    return {"session": session, "started": said[0]["ts"] if said else 0.0, "ended": said[-1]["ts"] if said else 0.0,
            "first": first[:FIRST_CHARS] + ("…" if len(first) > FIRST_CHARS else ""),
            "counts": {who: sum(1 for t in said if t["who"] == who) for who in ("you", "hq", "from")}, **extra}


# The archive

def _index_path(root=None) -> Path:
    return folder(root) / "index.json"


def index(root=None) -> dict:
    """{session: meta} for every copied conversation; rebuilt from the copies when index.json is lost or unreadable."""
    data = store.read_json(_index_path(root), None)
    if isinstance(data, dict):
        return data
    rebuilt = {}
    for path in folder(root).glob("*.json"):
        if path.name in ("index.json", "scan.json"):
            continue
        record = store.read_dict(path)
        if record.get("session"):
            rebuilt[record["session"]] = {k: v for k, v in record.items() if k != "turns"}
    _write(_index_path(root), rebuilt)
    return rebuilt


def archive(session, path=None, root=None, ended_by=None, handoff=None) -> dict:
    """Copy one conversation into the archive, over an older copy of it. `handoff`: the text a rotation left for the next HQ."""
    path = Path(path) if path else agents_transcript(session)
    if not path or not path.is_file():
        raise UserError(f"no transcript for {session}")
    said = turns(path)
    known = index(root).get(session) or {}
    stat = path.stat()
    extra = {"source": str(path), "size": stat.st_size, "mtime": stat.st_mtime, "archived": time.time(), "format": FORMAT,
             "ended_by": ended_by or known.get("ended_by"), "handoff": known.get("handoff")}
    if handoff:
        target = folder(root) / "handoffs" / f"{session}.md"
        target.parent.mkdir(mode=0o700, exist_ok=True)
        store.write_text(target, handoff, mode=0o600)
        extra["handoff"] = f"handoffs/{session}.md"
    meta = _meta(session, said, **extra)
    _write(folder(root) / f"{session}.json", {**meta, "turns": said})
    with store.locked("locks/hq-history.lock"):
        _write(_index_path(root), {**index(root), session: meta})
    return meta


def agents_transcript(session):
    found = list((agents.claude_dir() / "projects").glob(f"*/{session}.jsonl")) if session else []
    return found[0] if found else None


def current(root=None):
    """The conversation HQ runs now, as hq.trusted_session reads it, or None."""
    base = _root(root)
    return (store.read_dict(base / "hq-start.json").get("session_id") or store.read_dict(base / "hq.json").get("session")) or None


def scan(root=None, name=None) -> list:
    """Copy every HQ transcript on disk that has no copy, or grew since its copy, but the running one. What was copied, by
    session. `scan.json` remembers each transcript that is not HQ's, so it is read once."""
    base = folder(root)
    seen_path = base / "scan.json"
    seen = store.read_dict(seen_path)
    forks = set(seen.get("forks") or [])
    known = index(root)
    running = current(root)
    copied, changed = [], False
    for path in sorted((agents.claude_dir() / "projects").glob("*/*.jsonl")):
        key = str(path)
        if seen.get(key) is False:
            continue
        session = path.stem
        if session == running or session in forks:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        if key not in seen:
            seen[key], changed = is_hq(path, name), True
            if not seen[key]:
                continue
        had = known.get(session)
        if had and had.get("size") == stat.st_size and had.get("format") == FORMAT:
            continue
        try:
            archive(session, path, root)
            copied.append(session)
        except (UserError, OSError):
            continue
    if changed:
        _write(seen_path, seen)
    return copied


def conversations(root=None, refresh=True) -> list:
    """Newest first: the running HQ (number 0, `live`), then every copy. Each a meta with its `n`."""
    if refresh:
        scan(root)
    rows = sorted(index(root).values(), key=lambda m: m.get("started") or 0, reverse=True)
    running = current(root)
    path = agents_transcript(running) if running else None
    live = [{**_meta(running, turns(path)), "live": True, "source": str(path)}] if path else []
    rows = [r for r in rows if r.get("session") != running]
    return [{**row, "n": n} for n, row in enumerate(live + rows, start=0 if live else 1)]


def find(ref, root=None, refresh=True) -> dict:
    """A conversation by its number, its session id or the start of one."""
    rows = conversations(root, refresh)
    ref = str(ref or "").strip()
    if ref.isdigit() and len(ref) < 6:
        hit = [r for r in rows if r["n"] == int(ref)]
    else:
        hit = [r for r in rows if r["session"] == ref] or [r for r in rows if ref and r["session"].startswith(ref)]
    if len(hit) != 1:
        raise UserError(f"no HQ conversation {ref!r}" if not hit else f"{ref!r} names {len(hit)} conversations: give more of the id")
    return hit[0]


def read(meta, root=None) -> list:
    """A conversation's turns: the running one from its transcript, a past one from its copy."""
    if meta.get("live"):
        return turns(meta["source"])
    return store.read_dict(folder(root) / f"{meta['session']}.json").get("turns") or []


def handoff_text(meta, root=None) -> str:
    if not meta.get("handoff"):
        return ""
    try:
        return (folder(root) / meta["handoff"]).read_text()
    except OSError:
        return ""


def matches(turn, needle) -> bool:
    return needle.lower() in turn["text"].lower()


def snippet(text, needle, width=SNIPPET) -> str:
    flat = " ".join(text.split())
    at = flat.lower().find(needle.lower())
    if at < 0:
        return flat[:width * 2]
    start, end = max(0, at - width), min(len(flat), at + len(needle) + width)
    return ("…" if start else "") + flat[start:end] + ("…" if end < len(flat) else "")


def search(needle, root=None, messages=False, limit=200) -> list:
    """(meta, turn index, turn) for each turn that holds `needle`, any case, newest conversation first."""
    found = []
    for meta in conversations(root):
        for i, turn in enumerate(read(meta, root)):
            if (messages or turn["who"] != "from") and matches(turn, needle):
                found.append((meta, i, turn))
                if len(found) >= limit:
                    return found
    return found


# Words

def when(ts) -> str:
    return time.strftime("%a %d %b %H:%M", time.localtime(ts)) if ts else "?"


def lasted(meta) -> str:
    seconds = max(0, int((meta.get("ended") or 0) - (meta.get("started") or 0)))
    return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m" if seconds >= 3600 else f"{seconds // 60}m"


def who_of(turn) -> str:
    return {"you": "You", "hq": "HQ"}.get(turn["who"]) or f"From {turn.get('from') or 'another session'}"


def as_markdown(meta, said, messages=False) -> str:
    head = [f"# HQ conversation {meta['n']} · {when(meta.get('started'))} to {when(meta.get('ended'))} ({lasted(meta)})",
            "", f"Session `{meta['session']}`" + (", running now" if meta.get("live") else ""), ""]
    body = []
    for turn in said:
        if turn["who"] == "from" and not messages:
            continue
        body += [f"## {who_of(turn)} · {time.strftime('%H:%M', time.localtime(turn['ts'])) if turn['ts'] else '?'}", "",
                 turn["text"], ""]
    return "\n".join(head + (body or ["(nothing said)"])) + "\n"


# Resuming

def resume(meta, root=None):
    """The full conversation, tools and all, in a new window in HQ's session: forked, so the old transcript is never written to, and
    named apart, so scan and doctor never take it for HQ. Only while Claude Code still keeps its transcript."""
    from athena.kernel import caps
    if meta.get("live"):
        raise UserError("that is the running HQ: it is in HQ's own window")
    path = agents_transcript(meta["session"])
    if not path:
        raise UserError(f"Claude Code no longer keeps conversation {meta['session'][:8]}'s transcript; "
                        f"`athena hq show {meta['n']}` still reads what was said")
    stamp = time.strftime("%m%d-%H%M", time.localtime(meta.get("started") or 0))
    label = f"hq-past-{stamp}"
    fork = str(uuid.uuid4())
    cwd = store.read_dict(_root(root) / "hq.json").get("cwd") or str(config.path("projects_dir"))
    argv = ["--resume", meta["session"], "--fork-session", "--session-id", fork, "--name", label]
    seen_path = folder(root) / "scan.json"
    with store.locked("locks/hq-history.lock"):  # a fork carries the old conversation's head, HQ's agent name in it
        seen = store.read_dict(seen_path)
        _write(seen_path, {**seen, "forks": [*(seen.get("forks") or []), fork]})
    run = ["/bin/sh", str(agents.launcher(label, cwd, argv))]
    backend = caps.CTX.backend
    space = store.read_dict(_root(root) / "hq.json").get("space")
    place = None
    if space:
        try:
            place = backend.new_window(space, cwd, run, window_label=f"HQ {when(meta.get('started'))}", block_label=label, focus=True)
        except Exception:  # noqa: BLE001  HQ's session is gone: a session of its own instead
            place = None
    if place is None:
        place = backend.create(label, cwd, run, block_label=label, window_label=label)
    return {"place": place, "fork": fork, "command": "claude " + " ".join(shlex.quote(a) for a in argv)}


# Browsing in a terminal: `athena hq browse`, and with --window in a window of its own in HQ's Rex session

BROWSE_LABEL = "hq-history"
WINDOW_LABEL = "hq history"
LIST_WIDTH = 44
REFRESH = 30  # seconds idle before the browser reads the list again
_LIST_MARKER = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
KEYS = "↑↓ pick  →/Tab read  ← back  / search  n/N next hit  m messages  R resume  r reload  q quit"


def wrap(text, width) -> list:
    """Lines no wider than `width`, keeping the text's own line breaks and its indent on a wrapped list item."""
    import textwrap
    out = []
    for line in text.splitlines() or [""]:
        if len(line) <= width:
            out.append(line)
            continue
        marker = _LIST_MARKER.match(line)
        indent = " " * (len(marker.group(0)) if marker else len(line) - len(line.lstrip(" ")))
        out += textwrap.wrap(line, width, subsequent_indent=indent[:width // 3], break_long_words=True, break_on_hyphens=False) or [""]
    return out


def layout(said, width, messages=False) -> list:
    """A conversation as (kind, text) lines for the reading pane: `head` for a turn's who and when, `text` for what was said."""
    lines = []
    for turn in said:
        if turn["who"] == "from" and not messages:
            continue
        stamp = time.strftime("%a %d %b %H:%M", time.localtime(turn["ts"])) if turn["ts"] else ""
        lines.append(("head", f"{who_of(turn)} · {stamp}"))
        lines += [("text", line) for line in wrap(turn["text"], max(width, 10))]
        lines.append(("text", ""))
    return lines or [("text", "(nothing said)")]


def hit_lines(lines, needle) -> list:
    return [i for i, (_, text) in enumerate(lines) if needle and needle.lower() in text.lower()]


def list_line(meta, width) -> str:
    started = time.strftime("%d %b %H:%M", time.localtime(meta.get("started") or 0))
    mark = "*" if meta.get("live") else " "
    return f"{meta['n']:>3}{mark}{started}  {meta.get('first') or ''}"[:width]


class Browser:
    """The state of `athena hq browse`, apart from curses: which conversation is picked, the reading pane's scroll, the search."""

    def __init__(self, root=None):
        self.root, self.messages, self.needle = root, False, ""
        self.rows, self.shown, self.pick, self.top, self.scroll, self.focus = [], [], 0, 0, 0, "list"
        self._said, self.status = {}, ""
        self.reload()

    def reload(self):
        """The list again, after a rotation or a while idle: the conversation picked stays picked, and where it was read."""
        picked, scroll = (self.current() or {}).get("session"), self.scroll
        self.rows = conversations(self.root)
        self._said.clear()
        self.filter(self.needle)
        at = next((i for i, r in enumerate(self.shown) if r["session"] == picked), None)
        if at is not None:
            self.pick, self.scroll = at, scroll

    def filter(self, needle):
        self.needle = needle.strip()
        if self.needle:
            hit = {m["session"] for m, _, _ in search(self.needle, self.root, self.messages, limit=100000)}
            self.shown = [r for r in self.rows if r["session"] in hit]
            self.status = f"{len(self.shown)} conversations hold {self.needle!r}"
        else:
            self.shown, self.status = list(self.rows), f"{len(self.rows)} HQ conversations"
        self.pick, self.top, self.scroll = 0, 0, 0

    def current(self):
        return self.shown[self.pick] if self.shown else None

    def said(self, meta):
        if meta["session"] not in self._said or meta.get("live"):
            self._said[meta["session"]] = read(meta, self.root)
        return self._said[meta["session"]]

    def lines(self, width):
        meta = self.current()
        return layout(self.said(meta), width, self.messages) if meta else [("text", "No HQ conversations.")]

    def move(self, delta):
        if self.shown:
            self.pick = max(0, min(len(self.shown) - 1, self.pick + delta))
            self.scroll = 0

    def step(self, delta, width):
        """Up or down: the list picks another conversation (at its first hit while searching); the reading pane scrolls."""
        if self.focus == "list":
            self.move(delta)
            if self.needle:
                self.first_hit(width)
        else:
            self.scroll = max(0, self.scroll + delta)

    def first_hit(self, width):
        hits = hit_lines(self.lines(width), self.needle)
        self.scroll = max(0, hits[0] - 2) if hits else 0

    def next_hit(self, width, back=False):
        hits = hit_lines(self.lines(width), self.needle)
        ahead = [h for h in hits if (h < self.scroll + 2 if back else h > self.scroll + 2)]
        if ahead:
            self.scroll = max(0, (ahead[-1] if back else ahead[0]) - 2)


def browse(root=None):
    import curses
    curses.wrapper(lambda screen: _browse(screen, Browser(root)))


def _ask(screen, prompt) -> str:
    import curses
    height, width = screen.getmaxyx()
    screen.move(height - 1, 0)
    screen.clrtoeol()
    screen.addnstr(height - 1, 0, prompt, width - 1, curses.A_BOLD)
    curses.echo()
    curses.curs_set(1)
    try:
        return screen.getstr(height - 1, len(prompt), max(1, width - len(prompt) - 1)).decode(errors="replace")
    finally:
        curses.noecho()
        curses.curs_set(0)


def _browse(screen, b):
    import curses
    curses.curs_set(0)
    curses.use_default_colors()
    screen.timeout(REFRESH * 1000)
    try:
        curses.init_pair(1, curses.COLOR_RED, -1)
        accent = curses.color_pair(1) | curses.A_BOLD
    except curses.error:
        accent = curses.A_BOLD
    while True:
        height, width = screen.getmaxyx()
        left = min(LIST_WIDTH, max(20, width // 3))
        right = max(10, width - left - 3)
        body = max(1, height - 2)
        screen.erase()
        if b.pick < b.top:
            b.top = b.pick
        elif b.pick >= b.top + body:
            b.top = b.pick - body + 1
        for row, meta in enumerate(b.shown[b.top:b.top + body]):
            here = b.top + row == b.pick
            style = curses.A_REVERSE if here and b.focus == "list" else (curses.A_BOLD if here else curses.A_NORMAL)
            screen.addnstr(row, 0, list_line(meta, left).ljust(left), left, style)
        for row in range(body):
            screen.addch(row, left + 1, curses.ACS_VLINE)
        lines = b.lines(right)
        b.scroll = max(0, min(b.scroll, len(lines) - 1))
        for row, (kind, text) in enumerate(lines[b.scroll:b.scroll + body]):
            style = accent if kind == "head" else curses.A_NORMAL
            screen.addnstr(row, left + 3, text, right, style)
            if b.needle and kind == "text":
                at = text.lower().find(b.needle.lower())
                if 0 <= at < right:
                    screen.addnstr(row, left + 3 + at, text[at:at + len(b.needle)], right - at, curses.A_REVERSE)
        meta = b.current()
        where = (f"{meta['n']} · {meta['session'][:8]} · {lasted(meta)} · line {b.scroll + 1}/{len(lines)}" if meta else "")
        footer = f" {b.status}{' · with messages' if b.messages else ''} · {where}"
        screen.addnstr(height - 2, 0, footer.ljust(width), width - 1, curses.A_REVERSE)
        screen.addnstr(height - 1, 0, KEYS, width - 1, curses.A_DIM)
        screen.refresh()
        key = screen.getch()
        page = max(1, body - 2)
        if key == -1:  # idle for REFRESH: a rotation may have added a conversation, and the running one grows
            b.reload()
            continue
        if key in (ord("q"), 27):
            return
        if key in (curses.KEY_RIGHT, 9, 10, 13, ord("l")) and b.focus == "list":
            b.focus = "read"
        elif key in (curses.KEY_LEFT, 9, ord("h")) and b.focus == "read":
            b.focus = "list"
        elif key in (curses.KEY_UP, ord("k"), curses.KEY_DOWN, ord("j"), curses.KEY_PPAGE, ord("b"), curses.KEY_NPAGE, ord(" ")):
            size = page if key in (curses.KEY_PPAGE, ord("b"), curses.KEY_NPAGE, ord(" ")) else 1
            b.step(-size if key in (curses.KEY_UP, ord("k"), curses.KEY_PPAGE, ord("b")) else size, right)
        elif key in (ord("g"), curses.KEY_HOME):
            b.scroll = 0
        elif key in (ord("G"), curses.KEY_END):
            b.scroll = len(lines) - body
        elif key == ord("/"):
            b.filter(_ask(screen, "search every HQ conversation (empty clears): "))
            b.first_hit(right)
        elif key in (ord("n"), ord("N")) and b.needle:
            b.next_hit(right, back=key == ord("N"))
        elif key == ord("m"):
            b.messages = not b.messages
            b.filter(b.needle)
        elif key == ord("r"):
            b.reload()
        elif key == ord("R") and meta:
            try:
                b.status = f"resumed {meta['n']} in a new window, forked as {resume(meta, b.root)['fork'][:8]}"
            except UserError as exc:
                b.status = str(exc)


def _athena() -> str:
    """The `athena` on PATH, the installed launcher: a release's own bin/athena can be pruned by a later update while the window runs."""
    import shutil
    return shutil.which("athena") or str(store.ROOT / "bin" / "athena")


def open_window(root=None, focus=True):
    """`athena hq browse` in a window of HQ's Rex session, right after HQ's own in the window order (the sidebar lists it under
    HQ): brought forward if one is still open, else opened. Without `focus`, as HQ's start and rotation keep it there, nothing
    is brought forward."""
    from athena.kernel import caps
    from athena.kernel.backend import BackendError
    backend = caps.CTX.backend
    base = _root(root)
    record = store.read_dict(base / "hq.json")
    space = record.get("space")
    mine = store.read_dict(base / "run" / "hq-browse.json")
    place, outcome = None, "opened"
    if mine.get("block") and space and space == mine.get("space"):
        try:
            if backend.has_block(agents.place_of(mine)):
                place, outcome = agents.place_of(mine), "kept"
        except BackendError:
            pass
    if place is None:
        if not space:
            raise UserError("no HQ session to open HQ history beside: `athena hq` opens HQ")
        argv = ["/usr/bin/env", f"ATHENA_STATE_DIR={base}", _athena(), "hq", "browse"]
        place = backend.new_window(space, record.get("cwd") or str(base), argv, window_label=WINDOW_LABEL, block_label=BROWSE_LABEL,
                                   focus=focus)
        store.write_json(base / "run" / "hq-browse.json", {"space": place.space, "window": place.window, "block": place.block})
    if record.get("window") and place.window and place.window != record["window"]:
        try:
            backend.move_window(space, place.window, record["window"])
        except BackendError:
            pass  # in the order Rex gave it: still there, only further down
    if focus and outcome == "kept":
        backend.focus(space, place.window)
        outcome = "focused"
    return {"outcome": outcome, "space": place.space, "window": place.window, "block": place.block}


def ensure_window(root=None) -> str:
    """HQ history's window beside HQ, as HQ's start and rotation keep it, unless config `hq_history_window` is false. What was
    done, or why not; never raises, since HQ is up either way."""
    if config.get("hq_history_window") is False:
        return "off (hq_history_window)"
    try:
        return open_window(root, focus=False)["outcome"]
    except Exception as exc:  # noqa: BLE001
        return f"not opened: {exc}"
