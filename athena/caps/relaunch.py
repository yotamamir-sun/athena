"""`athena relaunch`: a live worker, or HQ, restarted in place: on its own conversation, with its own flags, in its own Rex window.

What a routing switch needs (router-watch hands athena's sessions here), done the way revive brings a pane back after a Rex restart,
and with revive's own pieces: its launch script made to resume the conversation (modules/revive/script.py), the ledger's checks on
whether a worker is athena's to bring back (plan.py), and one Claude at a time, each given PACE_LIMIT to come up before the next.

For each, in turn, HQ always last:

    quiet (idle, nothing typed) -> its launch script resumed -> a new block split from the old one, in the same window, waiting
    -> /exit (no background work) -> the go: the new block runs the script -> the new block on record (ledger `update`, or
    hq.json) -> the old block closed -> its Claude up -> HQ's routine to its inbox, or a worker whose turn was cut told to carry on

The new block opens before the old Claude exits because a Claude may be its block's own program: its exit ends the block, and a
window whose last block ends goes with it. One that doesn't exit has its new block closed, and stays as it was.

A worker mid-turn is never cut: `--if-idle` skips it and says so (exit 3), else it gets QUIET_WAIT to finish. One stuck retrying a
relay that is gone counts as idle: its turn is interrupted, as nothing comes of it, and it is told to carry on once back. A Claude
started from inside one of the sessions it relaunches would end with it, so that call detaches first, as `hq rotate` does.
"""
import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections import namedtuple

from athena.cli import UserError
from athena.kernel import agents, caps, inbox, ledger, sandbox, store
from athena.kernel.backend import BackendError
from athena.modules.revive import plan, script
from athena.modules.revive import PACE_LIMIT

SUMMARY = "restart a live worker, or HQ, on its own conversation in its own window"
QUIET_WAIT = float(os.environ.get("ATHENA_RELAUNCH_QUIET_WAIT") or 120)  # seconds a busy one gets to go quiet, without --if-idle
EXIT_GRACE = 15.0
STUCK_WAIT = 15.0  # seconds a Claude stuck retrying a dead relay gets to stop once interrupted
START_WAIT = 10.0  # seconds HQ's SessionStart hook gets to write hq-start.json for the new Claude
STUCK = re.compile(r"(?:Connection refused|ECONNREFUSED|ECONNRESET|socket hang up).*Retrying in \d+s", re.IGNORECASE)
CARRY_ON = ("athena relaunched you on this conversation (the model routing changed) while a request kept failing to reach its "
            "relay: carry on where you left off.")
RELAUNCHED, SKIPPED, FAILED = "relaunched", "skipped", "failed"
EXIT_LINGER = 600.0  # seconds more a Claude sent /exit gets to end, past EXIT_GRACE
GO_WAIT = 3000  # half-seconds a new block not on record waits for its go while the old Claude still runs, then gives up
SELF_GO = 60  # half-seconds after the old Claude is gone with no go yet (the relaunch died, or gave up waiting) before it starts anyway
# The new block's program until the go: $1 the go file, $2 the launch script, which it becomes, $3 the old Claude's pid or "", $4 the
# keep file. The go is athena's; the old Claude long gone with none is the fallback, so a relaunch cut short never leaves the worker
# with no Claude. One put on record before its go (the keep file) never gives up: the worker's record names it.
WAITER = (f'i=0; g=0; while [ ! -e "$1" ]; do if [ -n "$3" ] && ! kill -0 "$3" 2>/dev/null; then g=$((g+1)); '
          f'[ "$g" -gt {SELF_GO} ] && break; else i=$((i+1)); [ "$i" -gt {GO_WAIT} ] && [ ! -e "$4" ] && exit 1; fi; sleep 0.5; '
          'done; rm -f "$1" "$4"; exec /bin/sh "$2"')

Target = namedtuple("Target", "name kind record")  # kind: plan.Kind
Outcome = namedtuple("Outcome", "name outcome detail place", defaults=("", None))


class Skip(Exception):
    """Left as it was, to be tried again: busy, typed into, background work."""


class Fail(Exception):
    """Can't be relaunched as things are; said, not retried."""


def _hq():
    return caps.get("hq")


def is_hq(name) -> bool:
    hq = _hq()
    return bool(hq) and name in ("hq", hq.name())


def _current(name, kind) -> Target:
    """Its record as it is now. Read again at its turn, as revive does: a run of several takes minutes, and meanwhile HQ may retire
    one. Fail when there is none to relaunch: one bad name fails alone, and the others in the run still go."""
    if kind is plan.Kind.HQ:
        hq = _hq()
        record = hq.load() if hq else {}
        if not record.get("space") or not record.get("block"):
            raise Fail("no HQ on record on this backend")
        return Target(hq.name(), kind, {**record, "name": hq.name()})
    worker = ledger.get(name)
    if not worker:
        raise Fail(f"no worker named {name}")
    if not ledger.managed(worker):
        raise Fail("not on this backend; it belongs to the old athena")
    return Target(name, kind, {**worker, "name": name})


def targets(names, every=False) -> list:
    """The ones asked for, each named once, HQ last. `every`: each live worker athena would bring back that has a block, then HQ.
    Only names and kinds: each record is read at its turn."""
    found = []
    if every:
        for name, worker in sorted(ledger.workers().items()):
            if ledger.managed(worker) and worker.get("block") and not plan.not_to_revive(worker):
                found.append(Target(name, plan.Kind.WORKER, None))
        hq = _hq()
        if hq and hq.load().get("block"):
            found.append(Target(hq.name(), plan.Kind.HQ, None))
    for name in names:
        target = Target(_hq().name(), plan.Kind.HQ, None) if is_hq(name) else Target(name, plan.Kind.WORKER, None)
        if target.name not in {t.name for t in found}:
            found.append(target)
    return sorted(found, key=lambda t: t.kind is plan.Kind.HQ)


def conversation(target):
    if target.kind is plan.Kind.HQ:
        return _hq().resumable(target.record)
    spawn = caps.get("spawn")
    return spawn.conversation(target.name, target.record) if spawn else target.record.get("session")


def _resumed_script(target, session) -> str:
    """The launch script as it will run: checked before anything is touched, written once the old Claude is gone."""
    try:
        return script.resumed(plan.launch_script(target.name).read_text(), target.name, session)
    except OSError as exc:
        raise Fail(f"its launch script can't be read: {exc.strerror or exc}")
    except script.NotLaunch as exc:
        raise Fail(f"its launch script isn't its Claude's launch: {exc}")


def _guard(name):
    """The heavy guard added to an older worker's settings, which its relaunch starts it on (heavy.py). A file it can't write is left:
    the relaunch is the point, and the worker comes back as it was."""
    heavy = caps.get("heavy")
    try:
        if heavy:
            heavy.guard_settings(name)
    except OSError:
        pass


def stuck_on_relay(backend, record) -> bool:
    """Working, and the bottom of its screen says it is retrying a connection that is refused: the relay it was started on is gone."""
    try:
        rows = [row for row in backend.screen(agents.place_of(record)).splitlines() if row.strip()][-8:]
    except BackendError:
        return False
    return any(STUCK.search(row) for row in rows)


def _claudes_named(name) -> list:
    """Pids of any Claude (or Pi) on this Mac started as `--name <name>`, whatever pid file says. ps that can't answer raises."""
    try:
        done = subprocess.run([agents._ps_program(), "-axo", "pid=,command="], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise agents.Unknown(f"ps did not answer: {type(exc).__name__}")
    if done.returncode != 0:
        raise agents.Unknown(f"ps failed ({done.returncode})")
    found = []
    for line in done.stdout.splitlines():
        parts = line.split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit() or not (agents._is_claude(parts[1]) or agents._is_pi(parts[1])):
            continue
        words = parts[1].split()
        if any(word == "--name" and following == name for word, following in zip(words, words[1:])):
            found.append(int(parts[0]))
    return found


def _none_there(backend, record):
    """None when no Claude of its runs at all, its block's included; else why that isn't sure. With no Claude on record (a pid file
    gone stale), one may still run there: exiting nothing and closing its block would leave it, and a second would resume its
    conversation."""
    named = _claudes_named(record["name"])
    if named:
        return f"a Claude named {record['name']} runs at pid {named[0]}, not the one on record"
    try:
        reported = backend.program_status(agents.place_of(record))
    except BackendError as exc:
        if exc.code != "not_found":
            raise
        return None  # its block is gone, and nothing runs in it
    if reported and reported.get("state"):
        return f"no Claude of its is on record, yet its block reports {reported['state']}"
    return None


def _quiet(backend, record):
    """None when it may be exited now: a Claude confirmed idle with nothing typed, or none at all, its block's included. Else why
    not, in a few words. BackendError (agents.Unknown too) when nobody can say."""
    now = agents.state(backend, record)
    if now["state"] is None:
        return _none_there(backend, record)
    if now["state"] not in agents.READY:
        return f"it is {now['state']}" + (f" ({now['msg']})" if now.get("msg") else "")
    if agents.typing(backend, record):
        return "its input box holds unsent text"
    return None


def _wait_quiet(backend, record, if_idle) -> bool:
    """True when its turn was cut (stuck on a dead relay). Skip when it doesn't go quiet in time: at once with `if_idle`."""
    try:
        why = _quiet(backend, record)
        if why and why.startswith("it is working") and stuck_on_relay(backend, record):
            backend.press(agents.place_of(record), "esc")
            deadline = time.monotonic() + STUCK_WAIT
            while why and time.monotonic() < deadline:
                time.sleep(0.5)
                why = _quiet(backend, record)
            if not why:
                return True
            raise Skip(f"stuck retrying a dead relay, and still {why[6:]} after an interrupt")
        deadline = time.monotonic() + (0 if if_idle else QUIET_WAIT)
        while why:
            if time.monotonic() >= deadline:
                raise Skip(why)
            time.sleep(1)
            why = _quiet(backend, record)
    except BackendError as exc:  # agents.Unknown too: nobody can say, so it is left alone
        raise Skip(f"its state can't be read: {exc}")
    return False


def _check_place(backend, target):
    record = target.record
    if not record.get("space") or not record.get("block"):
        raise Fail("no block on record")
    try:
        label = backend.block_label(agents.place_of(record))
    except BackendError:
        label = None  # a block that is gone is replaced all the same
    if label and label != target.name:
        raise Fail(f"its block on record is labelled for {label}")


class Pending(Exception):
    """/exit was sent and its Claude still runs: the new block is left waiting, and starts it once that Claude is gone."""


def _gone(name) -> bool:
    try:
        return not agents.stat_of(name)
    except agents.Unknown:
        return False


def _submit_exit(backend, record):
    """/exit typed and submitted, or Skip with it known not to be. Submitted is seen, not assumed: its Claude ends, or /exit has left
    its box. Still in the box after three Enters, it is cleared; a screen nobody can read counts as not submitted. Claude's
    background-work dialog is cancelled, as that exit would stop the work."""
    name, place = record["name"], agents.place_of(record)
    if agents.agent_of(record) == "pi":  # no box to type in: its extension quits it once idle
        agents.post(name, {"kind": "quit"})
        return
    if agents.typing(backend, record):
        raise Skip("its input box holds unsent text")
    try:
        backend.type(place, "/exit")
    except BackendError as exc:
        raise Skip(f"/exit couldn't be typed: {exc}")
    time.sleep(0.2)
    for _ in range(3):
        try:
            backend.press(place, "enter")
        except BackendError:
            pass
        time.sleep(0.5)
        if _gone(name):
            return
        try:
            screen, styled = backend.screen(place), backend.screen(place, styled=True)
        except BackendError:
            continue
        if agents.exit_screen(screen) == "confirm":
            backend.press(place, "esc")
            raise Skip("it has background work running")
        if agents.box_text(styled) != "/exit":
            return
    try:
        if agents.box_text(backend.screen(place, styled=True)) == "/exit":
            backend.press(place, "ctrl+c")
    except BackendError:
        pass
    raise Skip("/exit was typed but not seen submitted")


def _exit(backend, record):
    """Asked once more just before /exit, as the split took a moment and a turn may have begun. Skip while /exit is known not to have
    gone in. Once it is submitted, it is what the Claude does that counts, not how fast: its hooks and servers may take a while.
    Pending when it outlasts EXIT_GRACE and EXIT_LINGER."""
    name = record["name"]
    try:
        why = _quiet(backend, record)
    except BackendError as exc:
        raise Skip(f"its state can't be read: {exc}")
    if why:
        raise Skip(why)
    if _gone(name):  # confirmed none at all, its block's included: nothing to exit
        return
    _submit_exit(backend, record)
    deadline = time.monotonic() + EXIT_GRACE + EXIT_LINGER
    while time.monotonic() < deadline:
        if _gone(name):
            return
        time.sleep(1)
    raise Pending(f"its Claude still runs {int(EXIT_GRACE + EXIT_LINGER)}s after /exit")


@contextlib.contextmanager
def _unkillable():
    """From /exit until the new block is on record a stop would leave the worker with no Claude, and the watch would retire it: a
    Bash tool's timeout, a closed terminal or ^C wait until this is through. Only the main thread can set handlers."""
    held = {}
    try:
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            held[sig] = signal.signal(sig, signal.SIG_IGN)
    except ValueError:
        pass
    try:
        yield
    finally:
        for sig, handler in held.items():
            signal.signal(sig, handler)


def go_file(name):
    return store.path("run", f"{name}.relaunch-go")


def keep_file(name):
    return store.path("run", f"{name}.relaunch-keep")


def _go(name):
    """The old Claude is gone and its pid off record: the waiting block may start the new one."""
    store.write_text(go_file(name), f"{time.time()}\n")


def _open(backend, target, path):
    """The new block, opened before the old Claude exits and waiting for the go: split from the old block, so the window always holds
    one of them and stays (a window whose last block ends goes with it, and an exiting Claude may be its block's own program). A new
    window of the space only when the old block is already gone."""
    record = target.record
    old = agents.place_of(record)
    cwd = record.get("path") or record.get("cwd") or os.path.dirname(str(path))
    go_file(target.name).unlink(missing_ok=True)
    keep_file(target.name).unlink(missing_ok=True)
    try:
        running = agents.stat_of(target.name)
    except agents.Unknown:
        running = None
    old_pid = str(agents.read_pid(target.name) or "") if running else ""
    argv = ["/bin/sh", "-c", WAITER, "athena-relaunch", str(go_file(target.name)), str(path), old_pid, str(keep_file(target.name))]
    try:
        new = backend.split(old, cwd, argv, target.name)
        return new._replace(window=new.window or old.window)
    except BackendError as exc:
        if exc.code != "not_found":
            raise
    window = agents.window_label(target.name, record) if target.kind is plan.Kind.WORKER else target.name
    return backend.new_window(old.space, cwd, argv, window_label=window, block_label=target.name)


def _close(backend, place):
    """A new block whose Claude never got its go: it ends with its waiter."""
    try:
        backend.close_block(place)
    except BackendError:
        pass


def _record(target, place, session):
    """The new block on record, before the old one closes: status, screen and the watch follow it from here."""
    if target.kind is plan.Kind.WORKER:
        ledger.append("update", target.name, space=place.space, window=place.window, block=place.block, relaunched=time.time())
        updated = {**target.record, "name": target.name, "space": place.space, "window": place.window, "block": place.block}
        try:  # its window keeps `<name> · <words>`, whichever way the new block came (REX-LABEL)
            agents.mend_window_label(caps.CTX.backend, updated)
        except (BackendError, OSError, ValueError):
            pass  # the watch's sessions tick puts it back
        return updated
    hq = _hq()
    updated = {**hq.load(), "backend": caps.CTX.backend.name, "space": place.space, "window": place.window, "block": place.block,
               "session": session}
    hq._save(updated)
    hq._label(caps.CTX.backend, place)
    return {**updated, "name": target.name}


def _up(backend, record, limit) -> str:
    """Its Claude's state once it shows one, or "" when it hasn't within `limit` seconds: the pace before the next one starts."""
    deadline = time.monotonic() + limit
    while True:
        try:
            now = agents.state(backend, record)["state"]
        except BackendError:
            now = None
        if now not in (None, "starting"):
            return now
        if time.monotonic() >= deadline:
            return ""
        time.sleep(1)


def _hq_start_matches(limit) -> str:
    """"" once HQ's SessionStart hook has written hq-start.json for the Claude now running; else what it says instead."""
    deadline = time.monotonic() + limit
    while True:
        pid = agents.read_pid(_hq().name())
        started = store.read_dict(store.path("hq-start.json"))
        if pid and started.get("pid") == pid:
            return ""
        if time.monotonic() >= deadline:
            return f"hq-start.json names pid {started.get('pid')}, HQ's Claude is {pid}"
        time.sleep(0.5)


def _after(backend, target, record, cut) -> str:
    """Once it is up: HQ's routine (its crons and watch are gone with its old Claude), or a cut turn's nudge. What to add to its line."""
    state = _up(backend, record, PACE_LIMIT)
    if not state:
        return f"its Claude hadn't come up after {int(PACE_LIMIT)}s"
    if state == "blocked":
        return "its Claude is up and stopped at a prompt"
    try:
        if target.kind is plan.Kind.HQ:
            hq = _hq()
            mismatch = _hq_start_matches(START_WAIT)
            inbox.deliver(backend, record, hq.ROUTINE, hq.SENDER, settle=hq.SETTLE)
            return f"routine sent; {mismatch}" if mismatch else "routine sent"
        if cut:
            agents.send(backend, record, CARRY_ON, wait_box=10)
            return "told to carry on"
    except (agents.Refused, BackendError) as exc:
        return f"up, but its prompt wasn't sent ({exc})"
    return ""


def relaunch(ctx, target, if_idle=False) -> Outcome:
    """One, start to end, on its record as it is now. Nothing on record changes until /exit is sent; after that, every step goes on to
    the end, and a stop waits until the new block is on record."""
    backend = ctx.backend
    try:
        target = _current(target.name, target.kind)
        record = target.record
        if target.kind is plan.Kind.WORKER:
            skipped = plan.not_to_revive(record)
            if skipped:
                raise Fail(f"not athena's to relaunch: {skipped[0].words}")
        _check_place(backend, target)
        session = conversation(target)
        if not session:
            raise Fail("no conversation on record")
        text = _resumed_script(target, session)
        lock = "locks/hq.lock" if target.kind is plan.Kind.HQ else f"locks/relaunch-{target.name}.lock"
        with store.locked(lock, blocking=False) as got:
            if not got:
                raise Skip("another relaunch or rotation of it is running")
            cut = _wait_quiet(backend, record, if_idle)
            if target.kind is plan.Kind.WORKER:
                _guard(target.name)
            path = plan.launch_script(target.name)
            store.write_text(path, text, mode=0o700)  # the same launch, resuming the conversation it is on: harmless if it stays
            try:
                place = _open(backend, target, path)
            except BackendError as exc:
                raise Fail(f"the new block didn't open ({exc}); its Claude was left running")
            with _unkillable():
                try:
                    _exit(backend, record)
                except Skip:
                    _close(backend, place)  # nothing was sent, or its exit was cancelled: its Claude stays where it is
                    raise
                except Pending as exc:  # /exit went in: its waiter starts it once the old one is gone, and is on record already
                    store.write_text(keep_file(target.name), f"{time.time()}\n")
                    _record(target, place, session)
                    raise Fail(f"{exc}; its new block {place.block} is on record and starts it once that Claude is gone")
                agents.pid_file(target.name).unlink(missing_ok=True)  # only the new Claude's pid is ever read
                _go(target.name)
                updated = _record(target, place, session)
                agents.close_replaced(backend, record, place)
    except Skip as exc:
        return Outcome(target.name, SKIPPED, str(exc))
    except Fail as exc:
        return Outcome(target.name, FAILED, str(exc))
    said = _after(backend, target, updated, cut)
    detail = f"on {session} in {place.block}" + (f"; {said}" if said else "")
    return Outcome(target.name, RELAUNCHED, detail, place)


def run_all(ctx, found, if_idle=False) -> list:
    """One at a time, each paced by the last one's coming up (in `relaunch`). HQ last. The one this (detached) run was started from
    is mid-turn running it: it gets time to finish that turn, `--if-idle` or not."""
    return [relaunch(ctx, target, if_idle and not _inside([target])) for target in found]


def _inside(found) -> bool:
    """Whether this process runs under one of `found`'s Claudes, which its /exit would end."""
    worker = os.environ.get("ATHENA_WORKER")
    return any((t.kind is plan.Kind.HQ and os.environ.get("ATHENA_ROLE") == "hq") or t.name == worker for t in found)


def _detach(argv) -> str:
    log = store.ensure("logs") / "relaunch.log"
    with open(log, "a") as out:
        subprocess.Popen([str(store.ROOT / "bin" / "athena"), "relaunch", *argv, "--now"], stdin=subprocess.DEVNULL, stdout=out,
                         stderr=out, start_new_session=True)
    return str(log)


def _configure(p):
    p.add_argument("names", nargs="*", metavar="worker|hq", help="the workers to relaunch, and `hq` for HQ")
    p.add_argument("--all", action="store_true", help="every live worker with a block, then HQ")
    p.add_argument("--if-idle", action="store_true", help="skip one that is mid-turn or typed into, and say so (exit 3), "
                                                          f"instead of giving it {int(QUIET_WAIT)}s to go quiet")
    p.add_argument("--json", action="store_true")
    p.add_argument("--now", action="store_true", help="internal: do it in this process, even from inside a session it relaunches")


def _run(args):
    if not args.names and not args.all:
        raise UserError("athena relaunch <worker>... | hq | --all [--if-idle]")
    found = targets(args.names, args.all)
    if not found:
        print("nothing to relaunch")
        return 0
    sandbox.require(UserError)
    if _inside(found) and not args.now:
        argv = [*args.names] + (["--all"] if args.all else []) + (["--if-idle"] if args.if_idle else [])
        print(f"relaunching {', '.join(t.name for t in found)} from outside this session; log at {_detach(argv)}")
        return 0
    outcomes = run_all(caps.CTX, found, args.if_idle)
    if args.json:
        print(json.dumps([{"name": o.name, "outcome": o.outcome, "detail": o.detail} for o in outcomes], indent=1))
    else:
        for o in outcomes:
            print(f"{o.name:<20} {o.outcome:<10} {o.detail}")
        sys.stdout.flush()
    if any(o.outcome == FAILED for o in outcomes):
        return 1
    return 3 if any(o.outcome == SKIPPED for o in outcomes) else 0


def commands():
    return {"relaunch": caps.Command(SUMMARY, _configure, _run)}
