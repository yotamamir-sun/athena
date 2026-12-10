"""`athena hq browse`: past HQ conversations in a terminal, the list on the left and the picked one on the right, drawn as Claude
Code draws a conversation (render.py), in a window of its own right after HQ's in HQ's Rex session.

The screen is written with escape sequences, not curses: curses can't send the OSC 8 hyperlinks that make a link, or an
`[Image #n]`, clickable. The mouse wheel scrolls (the terminal's alternate-scroll mode turns it into arrow keys), and clicks are
left to the terminal, so a click on a link opens it."""
import os
import select
import shutil
import signal
import sys
import termios
import tty
from urllib.parse import quote

from athena.caps import hq_history as core
from athena.caps.hq_history import render
from athena.cli import UserError
from athena.kernel import agents, config, store

BROWSE_LABEL = "hq-history"
WINDOW_ENV = "ATHENA_HQ_BROWSE_WINDOW"  # set in the window beside HQ: its browser records its pid and closes the window on quit
WINDOW_LABEL = "hq history"
LIST_WIDTH = 46
REFRESH = 30  # seconds idle before the list is read again: a rotation adds a conversation, and the running one grows
KEYS = ("↑↓ pick or scroll  ←→ list/read  [ ] prev/next  PgUp/PgDn  g/G top/end  / search  n/N hits  m unfold  "
        "h hide tools+messages  R resume  r reload  q quit  (click a link or [Image #n] to open it)")
SEQUENCES = {"\x1b[A": "up", "\x1bOA": "up", "\x1b[B": "down", "\x1bOB": "down", "\x1b[C": "right", "\x1bOC": "right",
             "\x1b[D": "left", "\x1bOD": "left", "\x1b[5~": "pgup", "\x1b[6~": "pgdn", "\x1b[H": "home", "\x1b[F": "end",
             "\x1b[1~": "home", "\x1b[4~": "end", "\x1bOH": "home", "\x1bOF": "end", "\x1b[Z": "backtab"}


def image_links(session, root=None):
    """{n: url} for a turn's pasted images: the dashboard's, which any browser opens, else the file's own."""
    dash = _dash_url()

    def links(turn):
        out = {}
        for n in (turn.get("images") or {}):
            path = core.image_path(session, turn, n, root)
            if path:
                out[n] = f"{dash}hq/{session}/image/{n}" if dash else "file://" + quote(str(path))
        return out
    return links


def _dash_url():
    from athena.kernel import caps
    board = caps.get("dash")
    return board.url() if board else None


class Browser:
    """Its state apart from the terminal: the conversations shown, which is picked, the reading pane's scroll, the search."""

    def __init__(self, root=None):
        self.root, self.needle, self.unfold, self.show_quiet = root, "", False, True
        self.rows, self.shown, self.pick, self.top, self.scroll, self.focus = [], [], 0, 0, 0, "list"
        self._said, self._laid, self.status = {}, {}, ""
        self.reload()

    def reload(self):
        """The list again: the conversation picked stays picked, and where it was read."""
        picked, scroll = (self.current() or {}).get("session"), self.scroll
        self.rows = core.conversations(self.root)
        self._said.clear()
        self._laid.clear()
        self.filter(self.needle)
        at = next((i for i, r in enumerate(self.shown) if r["session"] == picked), None)
        if at is not None:
            self.pick, self.scroll = at, scroll

    def filter(self, needle):
        self.needle = needle.strip()
        if self.needle:
            hit = {m["session"] for m, _, _ in core.search(self.needle, self.root, messages=self.show_quiet, limit=100000)}
            self.shown = [r for r in self.rows if r["session"] in hit]
            self.status = f"{len(self.shown)} conversations hold {self.needle!r}"
        else:
            self.shown, self.status = list(self.rows), f"{len(self.rows)} HQ conversations"
        self.pick, self.top, self.scroll = 0, 0, 0

    def current(self):
        return self.shown[self.pick] if self.shown else None

    def said(self, meta):
        if meta["session"] not in self._said or meta.get("live"):
            self._said[meta["session"]] = core.read(meta, self.root)
        return self._said[meta["session"]]

    def lines(self, width) -> list:
        meta = self.current()
        if not meta:
            return [[("No HQ conversations.", ("dim",), None)]]
        key = (meta["session"], width, self.unfold, self.show_quiet)
        if key not in self._laid or meta.get("live"):
            self._laid[key] = render.conversation(self.said(meta), width, image_links(meta["session"], self.root), self.unfold,
                                                  self.show_quiet)[0]
        return self._laid[key]

    def hits(self, width) -> list:
        needle = self.needle.lower()
        return [i for i, line in enumerate(self.lines(width)) if needle and needle in render.plain(line).lower()]

    def move(self, delta):
        if self.shown:
            self.pick = max(0, min(len(self.shown) - 1, self.pick + delta))
            self.scroll = 0

    def step(self, delta, width):
        """The list picks another conversation (at its first hit while searching); the reading pane scrolls."""
        if self.focus == "list":
            self.move(delta)
            if self.needle:
                self.first_hit(width)
        else:
            self.scroll = max(0, self.scroll + delta)

    def first_hit(self, width):
        hits = self.hits(width)
        self.scroll = max(0, hits[0] - 2) if hits else 0

    def next_hit(self, width, back=False):
        hits = self.hits(width)
        ahead = [h for h in hits if (h < self.scroll + 2 if back else h > self.scroll + 2)]
        if ahead:
            self.scroll = max(0, (ahead[-1] if back else ahead[0]) - 2)


def list_line(meta, width) -> str:
    import time
    started = time.strftime("%d %b %H:%M", time.localtime(meta.get("started") or 0))
    mark = "●" if meta.get("live") else " "
    text = f"{meta['n']:>3}{mark}{started}  {meta.get('first') or ''}"
    return text[:render._cut(text, width)] if render.width_of(text) > width else text + " " * (width - render.width_of(text))


class Screen:
    """The terminal, raw: the alternate screen, no cursor, the wheel as arrow keys; restored however it ends."""

    def __init__(self):
        self.fd = sys.stdin.fileno()
        self.saved = termios.tcgetattr(self.fd)
        self.wake_r, self.wake_w = os.pipe()

    def __enter__(self):
        tty.setcbreak(self.fd)
        signal.signal(signal.SIGWINCH, lambda *_: os.write(self.wake_w, b"r"))
        self.write("\x1b[?1049h\x1b[?25l\x1b[?1007h")
        return self

    def __exit__(self, *exc):
        self.write("\x1b[?1007l\x1b[?25h\x1b[?1049l")
        termios.tcsetattr(self.fd, termios.TCSADRAIN, self.saved)
        signal.signal(signal.SIGWINCH, signal.SIG_DFL)

    def write(self, text):
        sys.stdout.write(text)
        sys.stdout.flush()

    def size(self):
        size = shutil.get_terminal_size((100, 30))
        return max(20, size.columns), max(5, size.lines)

    def keys(self, timeout):
        """The keys pressed, by name or as typed; [] after `timeout` seconds with none; ["resize"] when the window changed."""
        ready, _, _ = select.select([self.fd, self.wake_r], [], [], timeout)
        if self.wake_r in ready:
            os.read(self.wake_r, 64)
            return ["resize"]
        if not ready:
            return []
        raw = os.read(self.fd, 1024).decode(errors="replace")
        out = []
        while raw:
            match = next((s for s in sorted(SEQUENCES, key=len, reverse=True) if raw.startswith(s)), None)
            if match:
                out.append(SEQUENCES[match])
                raw = raw[len(match):]
            elif raw.startswith("\x1b[") or raw.startswith("\x1bO"):
                end = next((i for i, ch in enumerate(raw[2:], 2) if ch.isalpha() or ch == "~"), len(raw) - 1)
                raw = raw[end + 1:]  # a sequence it has no use for
            else:
                out.append({"\x1b": "esc", "\t": "tab", "\r": "enter", "\n": "enter", "\x7f": "backspace"}.get(raw[0], raw[0]))
                raw = raw[1:]
        return out


def draw(screen, b, prompt=None):
    cols, rows = screen.size()
    left = min(LIST_WIDTH, max(24, cols // 4))
    right = max(10, cols - left - 3)
    body = rows - 2
    if b.pick < b.top:
        b.top = b.pick
    elif b.pick >= b.top + body:
        b.top = b.pick - body + 1
    lines = b.lines(right)
    b.scroll = max(0, min(b.scroll, max(0, len(lines) - body)))
    out = ["\x1b[H"]
    for row in range(body):
        i = b.top + row
        cell = list_line(b.shown[i], left) if i < len(b.shown) else " " * left
        if i == b.pick and i < len(b.shown):
            cell = f"\x1b[{'7' if b.focus == 'list' else '1'}m{cell}\x1b[0m"
        at = b.scroll + row
        reading = render.ansi(lines[at], right, b.needle) if at < len(lines) else " " * right
        out.append(f"{cell} \x1b[2m│\x1b[0m {reading}\x1b[0m\r\n")
    meta = b.current()
    where = (f"{meta['n']} · {meta['session'][:8]} · {core.lasted(meta)} · line {b.scroll + 1}/{len(lines)}" if meta else "")
    footer = f" {b.status}{' · unfolded' if b.unfold else ''}{'' if b.show_quiet else ' · tools and messages hidden'} · {where}"
    out.append(f"\x1b[7m{footer[:cols].ljust(cols)}\x1b[0m\r\n")
    last = prompt if prompt is not None else KEYS
    out.append(f"\x1b[{'1' if prompt is not None else '2'}m{last[:cols].ljust(cols)}\x1b[0m")
    screen.write("".join(out))


def ask(screen, b, prompt) -> str:
    typed = ""
    while True:
        draw(screen, b, f"{prompt}{typed}")
        for key in screen.keys(None):
            if key == "enter":
                return typed
            if key == "esc":
                return b.needle
            if key == "backspace":
                typed = typed[:-1]
            elif len(key) == 1 and key.isprintable():
                typed += key


def _pid_file(root=None):
    return core._root(root) / "run" / "hq-browse.pid"


def running(root=None) -> bool:
    """Whether the browser its window was opened for still runs: a block stays after its program exits."""
    try:
        pid = int(_pid_file(root).read_text().strip())
        os.kill(pid, 0)
        return True
    except (OSError, ValueError):
        return False


def browse(root=None):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise UserError("hq browse needs a terminal: `athena hq browse --window` opens one beside HQ, `athena hq history` prints")
    own_window = os.environ.get(WINDOW_ENV) == "1"
    if own_window:
        store.write_text(_pid_file(root), f"{os.getpid()}\n")
    b = Browser(root)
    try:
        with Screen() as screen:
            while True:
                draw(screen, b)
                keys = screen.keys(REFRESH)
                if not keys:
                    b.reload()
                    continue
                cols, rows = screen.size()
                right, page = max(10, cols - min(LIST_WIDTH, max(24, cols // 4)) - 3), max(1, rows - 4)
                if any(key in ("q", "esc") for key in keys):
                    return
                for key in keys:
                    handle(b, key, right, page, screen)
    finally:
        if own_window:
            _close_own_window(root)


def _close_own_window(root=None):
    """Quitting the window beside HQ closes it, so no dead block is left in HQ's session; HQ's next start or rotation opens it
    again. Never raises: the browser has ended either way."""
    from athena.kernel import caps
    _pid_file(root).unlink(missing_ok=True)
    mine = store.read_dict(core._root(root) / "run" / "hq-browse.json")
    if mine.get("block") and mine.get("block") == os.environ.get("REX_BLOCK"):
        try:
            caps.CTX.backend.close_block(agents.place_of(mine))
        except Exception:  # noqa: BLE001
            pass


def handle(b, key, width, page, screen=None):
    """One key: what it does to the browser's state. Kept apart from the terminal, so it can be tested."""
    if key in ("right", "enter", "l") and b.focus == "list":
        b.focus = "read"
    elif key in ("left", "backtab") or (key == "tab" and b.focus == "read"):
        b.focus = "list"
    elif key == "tab":
        b.focus = "read"
    elif key in ("up", "k"):
        b.step(-1, width)
    elif key in ("down", "j"):
        b.step(1, width)
    elif key in ("pgup", "b"):
        b.step(-page, width)
    elif key in ("pgdn", " "):
        b.step(page, width)
    elif key in ("home", "g"):
        b.scroll = 0
    elif key in ("end", "G"):
        b.scroll = len(b.lines(width))
    elif key == "[":
        b.move(-1)
    elif key == "]":
        b.move(1)
    elif key == "/" and screen is not None:
        b.filter(ask(screen, b, "search every HQ conversation (empty clears, Esc keeps): "))
        b.first_hit(width)
    elif key in ("n", "N") and b.needle:
        b.next_hit(width, back=key == "N")
    elif key == "m":
        b.unfold = not b.unfold
    elif key == "h":
        b.show_quiet = not b.show_quiet
    elif key == "r":
        b.reload()
    elif key == "R" and b.current():
        try:
            b.status = f"resumed {b.current()['n']} in a new window, forked as {core.resume(b.current(), b.root)['fork'][:8]}"
        except UserError as exc:
            b.status = str(exc)
    return None


# Its window beside HQ

def _athena() -> str:
    """The `athena` on PATH, the installed launcher: a release's own bin/athena can be pruned by a later update while the window runs."""
    return shutil.which("athena") or str(store.ROOT / "bin" / "athena")


def open_window(root=None, focus=True):
    """`athena hq browse` in a window of HQ's Rex session, right after HQ's own in the window order (the sidebar lists it under
    HQ): brought forward if one is still open, else opened. Without `focus`, as HQ's start and rotation keep it there, nothing
    is brought forward."""
    from athena.kernel import caps
    from athena.kernel.backend import BackendError
    backend = caps.CTX.backend
    base = core._root(root)
    record = store.read_dict(base / "hq.json")
    space = record.get("space")
    mine = store.read_dict(base / "run" / "hq-browse.json")
    place, outcome = None, "opened"
    if mine.get("block") and space and space == mine.get("space"):
        try:
            if backend.has_block(agents.place_of(mine)):
                if running(root):
                    place, outcome = agents.place_of(mine), "kept"
                else:
                    backend.close_block(agents.place_of(mine))  # its browser exited and left the block: a new one replaces it
        except BackendError:
            pass
    if place is None:
        if not space:
            raise UserError("no HQ session to open HQ history beside: `athena hq` opens HQ")
        argv = ["/usr/bin/env", f"ATHENA_STATE_DIR={base}", f"{WINDOW_ENV}=1", _athena(), "hq", "browse"]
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
