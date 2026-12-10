"""HQ-HISTORY: every past HQ conversation, kept in the state dir as what was said, so a rotation never loses one.

A rotation ends HQ's conversation. Claude Code keeps its transcript only for `cleanupPeriodDays` (30 unless set), and
scrollback goes with the window. So each conversation is copied into `hq-history/<session>.json` as its turns: what the
human said, what HQ answered, each tool call as a line, the messages other sessions sent it (the watch, workers, doctor),
and the images the human pasted (`images/<session>/`). Tool results, thinking and subagents' reports are left out.
`index.json` beside them is the listing, rebuilt from the copies when lost. `render.py` draws a conversation for a terminal
and `terminal.py` is `athena hq browse`.

A copy is written when `athena hq rotate` ends a conversation, with the handoff it left (`handoffs/<session>.md`). Any HQ
transcript still on disk that has no copy, or has grown since its copy, is copied by `scan`, which the listing, `show` and the
dashboard run first, so conversations from before this existed are found too. A transcript is HQ's when its head names
config's HQ name as its agent name. The conversation HQ runs now is never copied: it is read from its transcript as it is.

`athena hq history`, `athena hq show <n|id>` and `athena hq resume <n|id>` are hq's verbs (caps/hq.py); the dashboard's
History page (`/hq`) reads the same functions. Numbers count back from now: 0 is the running HQ, 1 the one before it.
"""
import json
import os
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
FORMAT = 3  # how `turns` reads a transcript: a copy made by an older reading is made again while its transcript is on disk
TOOL_CHARS = 80
QUIET = ("from", "tool")  # turns that are not the conversation itself: shown folded, searched only when asked

_IMAGE = re.compile(r"\[Image #(\d+)\]")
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


def _tool_line(part) -> str:
    """A tool call as Claude Code heads it: its name and the one argument that says what it did."""
    name, given = str(part.get("name") or "tool"), part.get("input") or {}
    short = name.split("__")[-1] if name.startswith("mcp__") else name
    for key in ("command", "description", "file_path", "pattern", "skill", "url", "query", "prompt", "path"):
        value = given.get(key) if isinstance(given, dict) else None
        if isinstance(value, str) and value.strip():
            if key in ("file_path", "path"):
                value = Path(value).name or value
            value = " ".join(value.split())
            return f"{short}({value[:TOOL_CHARS]}{'…' if len(value) > TOOL_CHARS else ''})"
    return short


def _save_images(content, text, image_dir) -> dict:
    """The images pasted with a message, written as <n>.<ext> under `image_dir`, by the `[Image #n]` the message names them by,
    in order: {n: file name}. A transcript holds them as base64; Claude Code's own copies are in a temporary folder."""
    import base64
    parts = [p for p in content if isinstance(p, dict) and p.get("type") == "image"] if isinstance(content, list) else []
    if not parts or image_dir is None:
        return {}
    numbers = [int(n) for n in _IMAGE.findall(text or "")]
    saved = {}
    for i, part in enumerate(parts):
        source = part.get("source") or {}
        if source.get("type") != "base64" or not source.get("data"):
            continue
        n = numbers[i] if i < len(numbers) else (max(numbers + list(saved) or [0]) + 1)
        ext = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}.get(source.get("media_type"), "png")
        target = Path(image_dir) / f"{n}.{ext}"
        if not target.exists():
            try:
                Path(image_dir).mkdir(mode=0o700, parents=True, exist_ok=True)
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(base64.b64decode(source["data"]))
            except (OSError, ValueError):
                continue
        saved[str(n)] = target.name
    return saved


def turns(path, image_dir=None) -> list:
    """The conversation in a transcript, oldest first: {ts, who: you|hq|tool|from, text}, `from` for a message's sender and
    `images` ({n: file name} under `image_dir`) for what the human pasted. HQ's text blocks in a row make one turn; each tool
    call is a `tool` turn of one line. A message queued while HQ was busy is in the transcript twice (queued, then delivered),
    so it is kept once."""
    out, seen = [], set()

    def add(ts, who, text, sender=None, images=None):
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
        if images:
            turn["images"] = images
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
        if kind == "assistant":
            for part in content if isinstance(content, list) else [{"type": "text", "text": content or ""}]:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text" and (part.get("text") or "").strip():
                    add(_ts(entry), "hq", part["text"].strip())
                elif part.get("type") == "tool_use":
                    add(_ts(entry), "tool", _tool_line(part))
            continue
        for text in _texts(content):
            if _INBOUND in text or "<cross-session-message" in text:
                for sender, words in _inbound(text):
                    add(_ts(entry), "from", words, sender)
            elif not entry.get("isMeta"):
                said = _human(text)
                if said:
                    add(_ts(entry), "you", said, images=_save_images(content, said, image_dir))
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
            "counts": {who: sum(1 for t in said if t["who"] == who) for who in ("you", "hq", "tool", "from")}, **extra}


def image_dir(session, root=None) -> Path:
    """Where a conversation's pasted images are kept: `images/<session>/<n>.<ext>`."""
    return folder(root) / "images" / session


def image_path(session, turn, n, root=None):
    """The file of `[Image #n]` in a turn of the human's, or None when the transcript held no image by that number."""
    name = (turn.get("images") or {}).get(str(n))
    path = image_dir(session, root) / name if name else None
    return path if path and path.is_file() else None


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
    said = turns(path, image_dir(session, root))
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
    live = [{**_meta(running, turns(path, image_dir(running, root))), "live": True, "source": str(path)}] if path else []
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
        return turns(meta["source"], image_dir(meta["session"], root))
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
            if (messages or turn["who"] not in QUIET) and matches(turn, needle):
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
    return {"you": "You", "hq": "HQ", "tool": "Tool"}.get(turn["who"]) or f"From {turn.get('from') or 'another session'}"


def as_markdown(meta, said, messages=False) -> str:
    head = [f"# HQ conversation {meta['n']} · {when(meta.get('started'))} to {when(meta.get('ended'))} ({lasted(meta)})",
            "", f"Session `{meta['session']}`" + (", running now" if meta.get("live") else ""), ""]
    body = []
    for turn in said:
        if turn["who"] in QUIET and not messages:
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




from athena.caps.hq_history.terminal import Browser, browse, ensure_window, open_window  # noqa: E402,F401  hq's verbs reach them here
