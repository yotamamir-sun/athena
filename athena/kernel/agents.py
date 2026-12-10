"""A Claude in a place: starting it, what state it is in, typing to it safely, stopping it. Backend-neutral.

Each Claude starts from a launcher that records its pid before exec, so the pid is ours, whichever backend ran it.
Nothing is typed into a Claude that is blocked, not ready, or holds text someone has not sent.
"""
import json
import os
import re
import shlex
import signal
import subprocess
import time
from pathlib import Path

from athena.kernel import config, store, sandbox
from athena.kernel.backend import BackendError, Place

READY = {"idle", "done"}
AGENTS = ("claude", "pi")  # what a worker can run; Claude is the default everywhere, and HQ is always Claude
STARTUP = re.compile(r"Quick safety check|trust this folder|Do you trust|Enter to confirm|Press Enter to continue")
_CSI = re.compile(r"\x1b\[([0-9;:?]*)([A-Za-z])")
_ANY_ESC = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_OPTION = re.compile(r"\d+\. ")


class Refused(Exception):
    def __init__(self, code, message=""):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


def place_of(record) -> Place:
    return Place(record.get("space"), record.get("block"), record.get("window"))


WINDOW_WORDS = 4  # at most this many words of a title after a worker's name on its window
WINDOW_SEP = " · "


def _without_ticket(text, linear) -> str:
    """`text` with its ticket id gone, however it is written there: `PLT-1`, `[PLT-1]`, `plt-1-` in a branch."""
    if not linear:
        return text
    return re.sub(rf"[\[(]?\b{re.escape(linear)}\b[\])]?[:·|—–_-]?", " ", text, flags=re.I)


def window_words(title=None, linear=None, branch=None, given=None) -> str:
    """The few words after a worker's name on its Rex window: `--label` as given, else its title's (no ticket id), else its branch's;
    lowercased, at most WINDOW_WORDS. "" when there are none."""
    if given and given.split():
        return " ".join(given.split())[:64]
    source = title or (branch.rsplit("/", 1)[-1] if branch else "")
    source = _without_ticket(source, linear)
    if not title:
        source = source.replace("-", " ").replace("_", " ")
    words = [w for w in source.lower().split() if w.strip(":·|—–-")]
    return " ".join(words[:WINDOW_WORDS]).strip(" :·|—–-")[:64]


def window_label(name, record=None) -> str:
    """What a worker's window is called in Rex: `<name> · <a few words>` (REX-LABEL). The words are the ledger's `window_words`,
    chosen at spawn; a worker from before them gets them from its title or branch. Just the name when there are none."""
    record = record or {}
    words = record.get("window_words")
    if words is None:
        words = window_words(record.get("title"), record.get("linear"), record.get("branch"))
    return f"{name}{WINDOW_SEP}{words}"[:128] if words and words != name else name


def mend_window_label(backend, record, windows=None):
    """A live worker's window that shows only its bare name (or no label) gets `<name> · <words>` back: a window made before
    window labels, or one a relaunch or a Rex restart left bare. Any other label is a person's, and stays. The label set, or None.
    `windows` is the space's [{id, label}] when the caller has it. Raises BackendError as the backend does."""
    name, space, window = record.get("name"), record.get("space"), record.get("window")
    want = window_label(name, record) if name else None
    if not want or want == name or not space or not window:
        return None
    windows = backend.windows(space) if windows is None else windows
    found = next((w for w in windows if w.get("id") == window), None)
    if found is None or (found.get("label") or name) != name:
        return None
    backend.label(place_of(record), window=want)
    return want


def _ps_program() -> str:
    return os.environ.get("ATHENA_PS") or "ps"


def claude_dir() -> Path:
    return Path(os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"))


def _run_dir() -> Path:
    return store.ensure("run")


def pid_file(name) -> Path:
    return store.path("run", f"{name}.pid")


def agent_of(record) -> str:
    """The program a worker runs: `claude` unless its record says otherwise."""
    return (record or {}).get("agent") or "claude"


def launcher(name, cwd, argv, env=None, agent="claude") -> Path:
    """The whole command in a file: nothing is typed, and no argument length limit applies."""
    claude = shlex.split(str(config.rex(agent)))
    words = sandbox.wrap(["env"] + [f"{k}={v}" for k, v in sorted((env or {}).items())] + claude + [str(a) for a in argv])
    path = _run_dir() / f"{name}.sh"
    text = (f"#!/bin/sh\necho $$ > {shlex.quote(str(pid_file(name)))}\ncd {shlex.quote(str(cwd))} || exit 111\n"
            "exec " + " ".join(shlex.quote(w) for w in words) + "\n")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o700)  # never readable by others, not even for an instant: it holds env
    with os.fdopen(fd, "w") as f:
        f.write(text)
    path.chmod(0o700)  # one made before keeps its old mode through O_CREAT
    return path


def start(backend, name, label, cwd, argv, env=None, repo=None, agent="claude", window=None) -> Place:
    """Given `repo`, in a window labelled `window` (window_label: its name and a few words) in the repo's session, made with its
    first worker: Rex's sidebar groups workers by repo. Without, in a session of its own. Its block carries its bare name."""
    window = window or name
    pid_file(name).unlink(missing_ok=True)
    forget_pi(name)  # a new worker of an old name never reads the old one's mark or messages, a quit retire left unread above all
    run = ["/bin/sh", str(launcher(name, cwd, argv, env, agent))]
    if not repo:
        return backend.create(label, cwd, run, block_label=name, window_label=window)
    with store.locked("locks/repo-sessions.lock"):
        key = os.path.realpath(str(repo))
        known = store.read_dict(_repo_sessions())
        space = known.get(key)
        if space and space in {s["id"] for s in backend.spaces()}:
            try:
                return backend.new_window(space, cwd, run, window_label=window, block_label=name)
            except BackendError as exc:
                if exc.code != "not_found":
                    raise
        place = backend.create(repo_session_label(key), cwd, run, block_label=name, window_label=window)
        store.write_json(_repo_sessions(), {**known, key: place.space})
        return place


def _repo_sessions() -> Path:
    return store.path("run", "repo-sessions.json")


def repo_session_label(key) -> str:
    """The label a repo's session is made with, and kept at: its folder's name."""
    return Path(key).name[:128]


def repo_session_labels() -> dict:
    """{space: the label athena made it with}, for each repo session on record."""
    return {space: repo_session_label(key) for key, space in store.read_dict(_repo_sessions()).items() if space}


def close(backend, record):
    """A worker's window, and its repo's session once no window is left in it. One from before repo sessions: its own session. A
    record with no window in a repo's session closes only its own block: closing the session would take other workers' windows."""
    with store.locked("locks/repo-sessions.lock"):
        shared = record["space"] in store.read_dict(_repo_sessions()).values()
        if not record.get("window") and not shared:
            backend.close_space(record["space"])
            return
        try:
            if record.get("window"):
                backend.close_window(place_of(record))
            elif record.get("block"):
                backend.close_block(place_of(record))
        except BackendError as exc:
            if exc.code != "not_found":
                raise
        try:
            left = backend.windows(record["space"])
        except BackendError as exc:
            if exc.code == "not_found":
                return
            raise
        if not left:
            backend.close_space(record["space"])
            forget_repo_session(record["space"])


def forget_repo_session(space):
    """Under locks/repo-sessions.lock: a closed repo session is made again by the next spawn."""
    known = store.read_dict(_repo_sessions())
    store.write_json(_repo_sessions(), {k: v for k, v in known.items() if v != space})


def restart(backend, record, name, cwd, argv, env=None, label=None, agent="claude", relay=False, in_place=False) -> Place:
    """In a new window of the same space when it still exists, else in a new space. Its window and block carry its name.
    The old block stays open: the caller records the new place, then closes it with close_replaced. With `relay`, the block runs
    `relay_script`, so a later relaunch can stay in it. With `in_place`, the new block then trades places with the old one, so it
    sits where the old one sat, beside the human's own blocks in that window, and the old one goes to the new window, which
    closes with it."""
    pid_file(name).unlink(missing_ok=True)
    run = ["/bin/sh", str(launcher(name, cwd, argv, env, agent))]
    if relay:
        _armed(name).unlink(missing_ok=True)  # a new relay never runs an arm left from before it
        run = ["/bin/sh", str(relay_script(name))]
    known = {s["id"] for s in backend.spaces()}
    if record.get("space") not in known:
        return backend.create(label or name, cwd, run, block_label=name, window_label=name)
    place = backend.new_window(record["space"], cwd, run, window_label=name, block_label=name, focus=True)
    if in_place and record.get("block") and record.get("window"):
        try:
            if backend.has_block(place_of(record)):
                backend.swap(place.space, place.block, record["block"])
                backend.focus(place.space, record["window"])
                return Place(place.space, place.block, record["window"])
        except BackendError:
            pass  # the old block went meanwhile: the new window stands
    return place


ARM_FRESH = 30  # seconds an arm is taken whoever wrote it: the /exit it was written for has just landed
ARM_STALE = 600  # seconds after which an arm is never taken, its rotation alive or not (a reused pid)


def relay_script(name) -> Path:
    """A block's program that outlives its Claude: `name`'s launcher as a child, run again while an arm is there to take, else
    done with its Claude's exit code. Rex can't start a program in a block whose program ended, so this is what lets a relaunch
    keep the block, and the scrollback above it. `rm` and `disarm` both unlink the arm: only one of them ever takes it. An arm is
    taken only while it is fresh (ARM_FRESH), or its rotation (the pid in it) still runs and it is not stale (ARM_STALE): one a
    killed rotation left is deleted, so a human's own /exit later ends HQ, and never brings back one nobody prompts."""
    path = _run_dir() / f"{name}.relay.sh"
    q = lambda p: shlex.quote(str(p))  # noqa: E731
    armed = q(_armed(name))
    text = (f"#!/bin/sh\necho $$ > {q(_relay_pid(name))}\nwhile :; do\n\t/bin/sh {q(_run_dir() / f'{name}.sh')}\n\tcode=$?\n"
            f"\towner=0; at=0\n\t[ -f {armed} ] && read owner at < {armed}\n"
            # digits only, leading zeros dropped (the shell reads 08 as bad octal), then at most 10; anything else is no arm
            f"\tcase \"$owner$at\" in *[!0-9]*|'') owner=0; at=0 ;; esac\n"
            f"\towner=${{owner#\"${{owner%%[!0]*}}\"}}; owner=${{owner:-0}}; at=${{at#\"${{at%%[!0]*}}\"}}; at=${{at:-0}}\n"
            f"\tcase \"$owner\" in ???????????*) owner=0 ;; esac\n\tcase \"$at\" in ???????????*) at=0 ;; esac\n"
            f"\tage=$(( $(date +%s) - at ))\n"  # an arm from the future (a clock stepped back) is stale, never fresh
            f"\tif [ $age -ge 0 ] && {{ [ $age -lt {ARM_FRESH} ] || {{ [ $age -lt {ARM_STALE} ] && [ $owner -gt 1 ] && "
            f"kill -0 $owner 2>/dev/null; }}; }}; then\n"
            f"\t\trm {armed} 2>/dev/null || exit $code\n"
            f"\telse\n\t\trm -f {armed}\n\t\texit $code\n\tfi\ndone\n")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o700)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    path.chmod(0o700)
    return path


def _relay_pid(name) -> Path:
    return store.path("run", f"{name}.relay.pid")


def _armed(name) -> Path:
    return store.path("run", f"{name}.relaunch")


def relaunchable(backend, record) -> bool:
    """Whether `record`'s Claude can be relaunched in its own block: the block is there and runs `relay_script`, which is still
    alive. A Claude started before the relay, or a relay that ended, can't be: its block has no program left to start another."""
    name = record.get("name")
    if not record.get("block"):
        return False
    try:
        if not backend.has_block(place_of(record)):
            return False
    except BackendError:
        return False
    return _relay_alive(name)


def arm(name, cwd, argv, env=None, agent="claude"):
    """Before its Claude exits: the launch its relay runs next, in the same block, once that Claude is gone. The arm names this
    process and when, so a relay never takes one whose rotation died long ago (relay_script)."""
    launcher(name, cwd, argv, env, agent)
    store.write_text(_armed(name), f"{os.getpid()} {int(time.time())}\n")


def disarm(name) -> bool:
    """True when the arm was still there and is now withdrawn; False when the relay took it first, and is relaunching."""
    try:
        _armed(name).unlink()
        return True
    except FileNotFoundError:
        return False


def relaunched(name, timeout=10.0) -> bool:
    """After an armed Claude exited: True once its relay took the arm, and the next Claude is starting in its block. False, with the
    arm withdrawn, when the relay ended or did not take it in time: the caller starts it elsewhere, and only one of them ever does."""
    deadline = time.monotonic() + timeout
    while _armed(name).exists():
        if time.monotonic() >= deadline or not _relay_alive(name):
            return not disarm(name)
        time.sleep(0.1)
    return True


def _relay_alive(name) -> bool:
    """Its relay's pid on record still runs that relay: a reused pid doesn't."""
    try:
        pid = int(_relay_pid(name).read_text().strip())
    except (OSError, ValueError):
        return False
    script = str(_run_dir() / f"{name}.relay.sh")
    return pid > 1 and any(script in line for line in _ps_lines("-o", "command=", "-p", str(pid)))


def close_replaced(backend, record, place):
    """The block `record` names, once `place` has replaced it in the same space and is on record. It may be the very block
    running this process: closing it can end it, so nothing may come after this that has to happen."""
    if record.get("space") != place.space or not record.get("block") or record["block"] == place.block:
        return
    try:
        backend.close_block(place_of(record))
    except BackendError:
        pass


def stat_of(name):
    """The process state of `name`'s own Claude, or None if none runs: its recorded pid, still a Claude, still started
    under that name. A crashed worker's pid can be reused, by another Claude too. Raises Unknown when ps can't answer."""
    return running([name]).get(name)


def running(names) -> dict:
    """{name: stat} for those of `names` whose Claude (or Pi) runs, in one ps. Pi sets its process title to `pi`, which hides its
    `--name`, so a Pi is its worker's only when athena's extension inside it wrote that same pid to `run/<name>.pi.json`."""
    pids = {name: read_pid(name) for name in names}
    found = _ps([p for p in pids.values() if p])
    out = {}
    for name, pid in pids.items():
        row = found.get(pid)
        words = row[1].split() if row else []
        if any(w == "--name" and following == name for w, following in zip(words, words[1:])):
            out[name] = row[0]
        elif row and _is_pi(row[1]) and pi_pid(name) == pid:
            out[name] = row[0]
    return out


def pi_mark(name) -> Path:
    """Written by athena's Pi extension as Pi starts: {pid, session}. Pi's process title hides the flags it was started with."""
    return store.path("run", f"{name}.pi.json")


def pi_pid(name):
    try:
        return int(store.read_dict(pi_mark(name)).get("pid"))
    except (TypeError, ValueError):
        return None


def read_pid(name):
    try:
        return int(pid_file(name).read_text().strip())
    except (OSError, ValueError):
        return None


def _is_claude(command: str) -> bool:
    head = (command or "").split(" ")[0]
    return "claude" in os.path.basename(head) or "/claude/versions/" in head


def _is_pi(command: str) -> bool:
    """Pi once its process title is set (`pi`), or node running Pi's command before that."""
    words = (command or "").split()
    if not words:
        return False
    if os.path.basename(words[0]) == "pi":
        return True
    return os.path.basename(words[0]) == "node" and len(words) > 1 and (os.path.basename(words[1]) == "pi" or "pi-coding-agent" in words[1])


class Unknown(BackendError):
    """Nobody can say. Never read as gone: anything destructive needs a confirmed absent."""

    def __init__(self, message=""):
        super().__init__("unknown", message)


def _ps(pids) -> dict:
    """{pid: (stat, command)} for those that are a Claude. A `ps` that cannot answer raises Unknown; it never reads as no process."""
    pids = [int(p) for p in pids if p]
    if not pids:
        return {}
    try:
        done = subprocess.run([_ps_program(), "-o", "pid=,stat=,command=", "-p",
                               ",".join(map(str, pids))], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Unknown(f"ps did not answer: {type(exc).__name__}")
    if done.returncode not in (0, 1) or done.returncode == 1 and done.stderr.strip():  # 1 and silent: none of them runs
        raise Unknown(f"ps failed ({done.returncode}): {done.stderr.strip()[:200]}")
    out = done.stdout
    found = {}
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and (_is_claude(parts[2]) or _is_pi(parts[2])):
            found[int(parts[0])] = (parts[1], parts[2])
    return found


def state(backend, record, name=None) -> dict:
    """{state, kind, msg, pid}: working, idle, done, blocked, starting, or None when no Claude runs there."""
    name = name or record.get("name")
    out = {"state": None, "kind": None, "msg": None, "pid": read_pid(name)}
    stat = stat_of(name)
    if not stat:
        return out
    if stat.startswith("T"):
        return {**out, "state": "blocked", "kind": "stopped", "msg": "Claude is stopped and not reading input"}
    place = place_of(record)
    reported = backend.program_status(place)
    if reported and reported.get("state") == "error" and agent_of(record) == "pi":
        return {**out, **reported, "state": "idle"}  # Pi says error once a run failed, and takes the next prompt as at idle
    if reported and reported.get("state"):
        return {**out, **reported}
    if STARTUP.search(backend.screen(place)):
        return {**out, "state": "blocked", "kind": "startup", "msg": "startup prompt"}
    return {**out, "state": "starting"}


def _faint_after(params: str, faint: bool) -> bool:
    """Whether text is faint or inverse after this SGR. A colour's own numbers are skipped, so a 2 inside one isn't faint."""
    args = iter((params or "0").split(";"))
    for arg in args:
        code = arg.partition(":")[0] or "0"
        if code in ("38", "48", "58"):
            if ":" not in arg:
                for _ in range(4 if next(args, "") == "2" else 1):
                    next(args, None)
        elif code in ("2", "7"):
            faint = True
        elif code in ("0", "22", "27"):
            faint = False
    return faint


def box_text(styled_screen: str):
    """What someone typed and hasn't sent, or None with no box on screen. Claude draws its placeholder and cursor faint or
    inverse, so only plain text counts. Rex draws spaces as cursor moves."""
    prompt = next((r for r in reversed(styled_screen.splitlines()) if _ANY_ESC.sub("", r).lstrip().startswith("❯")), None)
    if prompt is None:
        return None
    typed, faint, at = [], False, 0
    for token in _CSI.finditer(prompt):
        if not faint:
            typed.append(prompt[at:token.start()])
        at = token.end()
        if token.group(2) == "m":
            faint = _faint_after(token.group(1), faint)
        elif token.group(2) == "C" and not faint:
            typed.append(" " * int(token.group(1) or 1))
    if not faint:
        typed.append(prompt[at:])
    return _ANY_ESC.sub("", "".join(typed)).replace("❯", "").strip()


def typing(backend, record) -> bool:
    """Fails closed: an unreadable screen or no box counts as someone typing. A Pi is never typed into (its inbox is read by
    athena's extension), so what is in its editor is never in the way."""
    if agent_of(record) == "pi":
        return False
    try:
        return box_text(backend.screen(place_of(record), styled=True)) != ""
    except BackendError:
        return True


def only_a_startup_prompt(backend, record, first_goal_waits=False) -> bool:
    """Whether `typing` said yes only because a startup prompt has no box: its option row reads as text, and no box fails closed.
    A startup prompt is what `state` says it is, so a Claude reporting a status has none, whatever words are on its screen. Past that,
    only a first goal whose Claude has shown nothing yet, as a launch that timed out leaves it. Text in a box is someone's."""
    try:
        now = state(backend, record)
        text = box_text(backend.screen(place_of(record), styled=True))
    except BackendError:
        return False
    if now["kind"] == "startup":
        return text is None or bool(_OPTION.match(text))
    return bool(first_goal_waits and text is None and now["state"] == "starting")


REFUSALS = {None: ("agent_not_found", "no Claude is running there"), "starting": ("agent_not_ready", "it is still starting")}


def _check_owner(backend, record):
    """Ids are only as good as the record holding them. A block labelled for someone else never gets this worker's text."""
    try:
        label = backend.block_label(place_of(record))
    except (BackendError, ValueError) as exc:
        raise Refused("unknown", str(exc))
    if label and record.get("name") and label != record["name"]:
        raise Refused("not_its_block", f"{record['name']}'s record points at the block of {label}")


def send(backend, record, text, submit=True, wait_box=0.0):
    """Type to a Claude, or raise Refused with nothing typed: it can't take input, someone's text is in its box, or nobody
    can say. A BackendError from here on means it may have been typed."""
    try:
        now = state(backend, record)
    except BackendError as exc:
        raise Refused("unknown", str(exc))
    if now["state"] == "blocked":
        raise Refused("agent_blocked", now.get("msg") or "it is blocked")
    if now["state"] in REFUSALS:
        raise Refused(*REFUSALS[now["state"]])
    _check_owner(backend, record)
    if agent_of(record) == "pi":
        if not submit:
            raise Refused("not_typed", "a Pi worker's messages go through its inbox and are always sent: there is no box to leave text in")
        post(record["name"], {"kind": "message", "text": text})
        return
    give_up = time.monotonic() + wait_box
    while typing(backend, record):
        if time.monotonic() > give_up:
            raise Refused("box_not_empty", "its input box holds unsent text")
        time.sleep(0.5)
    target = place_of(record)
    backend.type(target, text)
    if submit:
        time.sleep(0.2)
        backend.press(target, "enter")


def inbox(name) -> Path:
    return store.path("run", "inbox", name)


def forget_pi(name):
    """A Pi worker's mark and the messages nobody read: once it is retired, or before a launch under its name."""
    pi_mark(name).unlink(missing_ok=True)
    folder = inbox(name)
    for left in (folder.glob("*") if folder.is_dir() else []):
        if left.is_file():
            left.unlink(missing_ok=True)
    try:
        folder.rmdir()
    except OSError:
        pass


def post(name, message: dict) -> Path:
    """A message for a Pi worker, picked up by athena's extension inside it within a second: {"kind": "message", "text"} goes to Pi
    as the human's own words (queued as a follow-up while it works), {"kind": "quit"} ends it once it is idle. Each in a file of
    its own, named so they sort in the order sent."""
    target = store.ensure("run", "inbox", name) / f"{time.time_ns():020d}-{os.getpid()}.json"
    store.write_text(target, json.dumps(message) + "\n", mode=0o600)
    return target


def wait(backend, record, until, timeout=30.0, poll=0.4) -> dict:
    deadline = time.monotonic() + timeout
    now = state(backend, record)
    while now["state"] not in until:
        if time.monotonic() >= deadline:
            raise Refused("timeout", f"{record.get('name')} is {now['state']}, not {sorted(map(str, until))}")
        time.sleep(poll)
        now = state(backend, record)
    return now


def exit_screen(screen: str):
    """What the screen wants after /exit, read from the bottom up: 'exited', 'submit', 'confirm', or None when no key may
    be sent. Enter on the dialog takes its first option, stopping the tasks; moving to the background is never picked."""
    rows = [" ".join(line.split()) for line in (screen or "").splitlines()]
    for at, row in reversed(list(enumerate(rows))):
        if row.startswith("Resume this session with:"):
            return "exited"
        if row.startswith("❯"):
            if row.startswith("❯ /exit"):
                return "submit"
            dialog = any("Background work is running" in above for above in rows[:at])
            return "confirm" if dialog and row == "❯ 1. Exit and stop tasks" else None
    return None


class BackgroundWork(Exception):
    pass


def graceful_exit(backend, record, grace=8.0, stop_tasks=True) -> bool:
    """/exit, one Enter on a screen that asks for exactly that. True when the Claude is gone. Never over unsent text."""
    name = record.get("name")
    if not stat_of(name):
        return True
    if agent_of(record) == "pi":
        return _pi_quit(name, grace)
    if typing(backend, record):
        return False
    place, pid = place_of(record), read_pid(name)
    try:
        backend.type(place, "/exit")
        time.sleep(0.2)
        backend.press(place, "enter")
    except BackendError:
        return False
    deadline, presses = time.monotonic() + grace, 0
    while stat_of(name) and read_pid(name) == pid:  # a pid of its own on record: a relay's next Claude, and this one is gone
        if time.monotonic() >= deadline:
            return False
        seen = None
        try:
            seen = exit_screen(backend.screen(place)) if presses < 3 else None
        except BackendError:
            pass
        if seen == "confirm" and not stop_tasks:
            backend.press(place, "esc")
            raise BackgroundWork(f"{record.get('name')} has background work running; its exit was cancelled")
        if seen in ("confirm", "submit"):
            backend.press(place, "enter")
            presses += 1
            time.sleep(0.5)
        else:
            time.sleep(0.2)
    return True


def _pi_quit(name, grace) -> bool:
    """Pi has no /exit screen: its extension is asked to shut it down, which Pi does once it is idle."""
    post(name, {"kind": "quit"})
    deadline = time.monotonic() + grace
    while stat_of(name):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)
    return True


def kill_if_alive(name, grace=3.0) -> bool:
    """SIGKILL `name`'s own Claude if it outlived its block, as Rex sends only SIGHUP. Never a pid that isn't that Claude's."""
    limit = time.monotonic() + grace
    while stat_of(name):
        if time.monotonic() >= limit:
            pid = read_pid(name)
            if not pid or pid <= 1:
                return False
            try:
                sandbox.kill(pid, signal.SIGCONT)
                sandbox.kill(pid, signal.SIGKILL)
                return True
            except OSError:
                return False
        time.sleep(0.2)
    return False


def _ps_lines(*args):
    try:
        return subprocess.run([_ps_program(), *args], capture_output=True, text=True, timeout=10).stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        return []


def family(name) -> dict:
    """{pid: command} of what else runs on this worker's terminal, nohup included, while its Claude is there to name that
    terminal. Only this user's. Something that made its own session has left the terminal, and that is the limit of this."""
    pid = read_pid(name)
    if not pid or pid <= 1:
        return {}
    tty = next(iter(_ps_lines("-o", "tty=", "-p", str(pid))), "").strip()
    if not tty or tty.startswith("?"):
        return {}
    found = {}
    for line in _ps_lines("-t", tty, "-o", "pid=,uid=,command="):
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1] == str(os.getuid()) and int(parts[0]) not in (pid, os.getpid()) and int(parts[0]) > 1:
            found[int(parts[0])] = parts[2]
    return found


def _started_by(pid, when) -> bool:
    """Whether this pid's process was already running at `when`. A start nobody can read isn't vouched for."""
    try:
        started = time.strptime(" ".join(_ps_lines("-o", "lstart=", "-p", str(pid))[0].split()), "%a %b %d %H:%M:%S %Y")
    except (IndexError, ValueError):
        return False
    return time.mktime(started) <= when + 1


def stop_leftovers(found, grace=3.0, listed_at=None) -> list:
    """What outlived its worker: only a pid still running the command it had when it was listed, TERM and then KILL. With `listed_at`,
    also only one started by then: a pid reused since, by the same command, isn't what was listed."""
    def same(pid, command):
        return any(line.strip() == command for line in _ps_lines("-o", "command=", "-p", str(pid))) and (listed_at is None or _started_by(pid, listed_at))
    left = {pid: command for pid, command in found.items() if pid > 1 and same(pid, command)}
    for pid in left:
        try:
            sandbox.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline and any(same(pid, command) for pid, command in left.items()):
        time.sleep(0.2)
    for pid, command in left.items():
        if same(pid, command):
            try:
                sandbox.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    return sorted(left.values())


def transcript_of(path, session=None, name=None):
    """This conversation's transcript, or None. With no session on record, the one its running Claude has open. Never the newest in
    the folder: any other Claude started in a worktree writes there too."""
    session = session or (session_id(read_pid(name)) if name else None)
    named = claude_dir() / "projects" / "".join(c if c.isalnum() else "-" for c in str(path)) / f"{session}.jsonl"
    return named if session and named.is_file() else None


def largest(names):
    """(worker, megabytes) of the running Claude using the most memory, or None."""
    pids = {read_pid(name): name for name in names}
    pids.pop(None, None)
    if not pids:
        return None
    try:
        out = subprocess.run([_ps_program(), "-o", "pid=,rss=", "-p", ",".join(map(str, pids))], capture_output=True,
                             text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    rows = [line.split() for line in out.splitlines()]
    sizes = [(int(r[1]), pids[int(r[0])]) for r in rows if len(r) == 2 and r[0].isdigit() and r[1].isdigit() and int(r[0]) in pids]
    if not sizes:
        return None
    kb, name = max(sizes)
    return name, kb // 1024


def session_id(pid):
    """The conversation a running Claude has open, from Claude's own registry."""
    data = store.read_json(claude_dir() / "sessions" / f"{pid}.json", {})
    return data.get("sessionId") if isinstance(data, dict) else None


def registry_entry(name=None, session=None):
    try:
        files = list((claude_dir() / "sessions").glob("*.json"))
    except OSError:
        return None
    for f in files:
        try:
            entry = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(entry, dict) and (entry.get("name") == name or (session and entry.get("sessionId") == session)):
            return entry
    return None
