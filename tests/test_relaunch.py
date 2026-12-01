"""`athena relaunch`, run by scripts/test.sh with its harness: an isolated HOME and state dir, the fake backend, the world door shut.

A Claude is "running" as ps tells it (an ATHENA_PS stub listing pid and `--name`). /exit typed and entered into its block ends it,
and its block with it, as a Claude that is its block's own program does in Rex. A split runs nothing in the fake backend: the new
block waits for its go, and the test's launch at the go stands in for the launch script: the new Claude's pid on record, its block
showing idle, and for HQ, its SessionStart hook writing hq-start.json. Launch scripts are athena's own (agents.launcher with spawn's
and hq's flags), so the flags asserted are the ones athena really launches with.
"""
import argparse
import contextlib
import io
import os
import shlex
import subprocess
from unittest import mock

from harness import Case

from athena.backends import fake
from athena.kernel import agents, caps, ledger, store

IDS = {"athena": "00000000-0000-4000-8000-0000000000a0", "w1": "00000000-0000-4000-8000-0000000000a1",
       "w2": "00000000-0000-4000-8000-0000000000a2"}
OLD_HQ = "00000000-0000-4000-8000-00000000000f"
STUCK = "✻ Thinking…\n  ⎿  API Error (Connection refused) · Retrying in 8s · attempt 3/10\n"


class RelaunchCase(Case):
    def setUp(self):
        super().setUp()
        self.relaunch = caps.get("relaunch")
        self.hq = caps.get("hq")
        self.spawn = caps.get("spawn")
        self.backend = caps.CTX.backend
        self.places, self.originals, self.pids = {}, {}, {}
        self.next_pid = 5000
        self.launched, self.waiting = [], {}
        self.hook, self.refuse_exit = True, False
        self.split = self.backend.split
        self.go = self.relaunch._go
        patches = [mock.patch.object(self.backend, "split", self.fake_split),
                   mock.patch.object(self.backend, "press", self.fake_press(self.backend.press)),
                   mock.patch.object(self.relaunch, "_go", self.fake_go), mock.patch.object(self.relaunch, "EXIT_GRACE", 1),
                   mock.patch.object(self.relaunch, "PACE_LIMIT", 2), mock.patch.object(self.hq, "SETTLE", 0),
                   mock.patch.object(self.relaunch, "START_WAIT", 1), mock.patch.object(self.relaunch, "STUCK_WAIT", 2)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    # --- processes, as ps tells them ---

    def ps(self):
        stub = self.stubs / "ps-running"  # `-o pid=,stat=,command=` for agents, `-axo pid=,command=` for a look at every process
        every = "".join(f'echo "{pid} claude --name {n} --model opus"; ' for n, pid in self.pids.items())
        listed = "".join(f'echo "{pid} S claude --name {n} --model opus"; ' for n, pid in self.pids.items())
        stub.write_text(f'#!/bin/sh\ncase "$*" in *-axo*) {every}: ;; *) {listed}: ;; esac\n')
        stub.chmod(0o755)
        self.env_set("ATHENA_PS", str(stub))

    def env_set(self, key, value):
        patch = mock.patch.dict("os.environ", {key: value})
        patch.start()
        self.addCleanup(patch.stop)

    def claude_up(self, name, block, state="idle", screen="❯ \n"):
        self.next_pid += 1
        self.pids[name] = self.next_pid
        agents.pid_file(name).parent.mkdir(parents=True, exist_ok=True)
        agents.pid_file(name).write_text(str(self.next_pid))
        self.ps()
        self.show(block, state, screen)
        return self.next_pid

    def show(self, block, state="idle", screen="❯ \n"):
        data = fake._load()
        for space in data["spaces"].values():
            if block in space["blocks"]:
                space["blocks"][block].update(status={"state": state}, screen=screen)
        fake._save(data)

    def fake_press(self, press):
        """Enter after /exit ends the Claude in that block, and the block with it; Escape stops a turn."""
        def pressed(place, *keys):
            press(place, *keys)
            name = next((n for n, p in self.places.items() if p.block == place.block), None)
            typed = [t for b, t in fake._load()["typed"] if b == place.block]
            if "enter" in keys and typed and typed[-1] == "/exit" and name in self.pids and not self.refuse_exit:
                del self.pids[name]
                self.ps()
                self.backend.close_block(place)
            if "esc" in keys:
                self.show(place.block, "idle")
        return pressed

    def fake_split(self, place, cwd, argv, label, ratio=50):
        """The split: a block waiting for its go."""
        new = self.split(place, cwd, argv, label, ratio)
        self.waiting[label] = (argv, new.block)
        return new

    def fake_go(self, name):
        """The go, then the launch script as it would run: a new pid, an idle Claude, HQ's SessionStart hook."""
        self.go(name)
        argv, block = self.waiting.pop(name)
        self.launched.append((name, argv, block))
        pid = self.claude_up(name, block)
        if name == "athena" and self.hook:
            store.write_json(store.path("hq-start.json"), {"source": "resume", "session_id": IDS["athena"], "pid": pid})

    # --- a fleet ---

    def add_hq(self):
        cwd = self.tmp / "projects"
        cwd.mkdir(exist_ok=True)
        place = self.backend.create("athena", cwd, ["/bin/sh", "athena.sh"], block_label="athena", window_label="athena")
        args = self.hq.claude_args()
        agents.launcher("athena", cwd, ["--resume", OLD_HQ, *args], {"ATHENA_ROLE": "hq"})
        store.write_json(store.path("hq.json"), {"backend": "fake", "space": place.space, "window": place.window,
                                                 "block": place.block, "cwd": str(cwd), "claude_args": args, "session": OLD_HQ})
        self.places["athena"] = place
        self.originals["athena"] = args
        pid = self.claude_up("athena", place.block)
        store.write_json(store.path("hq-start.json"), {"source": "resume", "session_id": IDS["athena"], "pid": pid})
        return place

    def add_worker(self, name, space=None):
        path = self.tmp / "worktrees" / name
        path.mkdir(parents=True, exist_ok=True)
        if space:
            place = self.backend.new_window(space, path, ["/bin/sh", f"{name}.sh"], window_label=name, block_label=name)
        else:
            place = self.backend.create("repo", path, ["/bin/sh", f"{name}.sh"], block_label=name, window_label=name)
        settings = self.spawn.settings_for(name, self.tmp / "brief.md")
        args = self.spawn.claude_args(name, "opus", "high", settings)
        agents.launcher(name, path, args, self.spawn.claude_env(name, path))
        ledger.append("spawn", name, repo=str(path), branch=f"t/{name}", path=str(path), backend="fake", space=place.space,
                      window=place.window, block=place.block, claude_args=args)
        store.write_json(store.path("workers", f"{name}.json"), {"name": name, "state": "idle", "session_id": IDS[name]})
        self.places[name] = place
        self.originals[name] = args
        self.claude_up(name, place.block)
        return place

    def fleet(self):
        self.add_hq()
        first = self.add_worker("w1")
        self.add_worker("w2", space=first.space)

    # --- what the fake backend holds ---

    def layout(self) -> dict:
        """{space: (windows, blocks)}: what a person sees in Rex's sidebar."""
        return {k: (sorted(v.get("windows") or {}), len(v["blocks"])) for k, v in fake._load()["spaces"].items()}

    def blocks(self, space) -> dict:
        return fake._load()["spaces"][space]["blocks"]

    def exec_words(self, name) -> list:
        line = next(l for l in store.path("run", f"{name}.sh").read_text().splitlines() if l.startswith("exec "))
        return shlex.split(line[len("exec "):])

    def run_cli(self, *argv) -> tuple:
        parser = argparse.ArgumentParser()
        command = self.relaunch.commands()["relaunch"]
        command.configure(parser)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = command.run(parser.parse_args(list(argv)))
        return code, out.getvalue()


def _strip_heavy_guard(name):
    """Settings as a worker spawned before the heavy guard has them."""
    import json as _json
    path = store.path("settings", f"{name}.json")
    settings = _json.loads(path.read_text())
    settings["hooks"]["PreToolUse"] = [e for e in settings["hooks"]["PreToolUse"] if not caps.get("heavy")._is_guard(e)]
    path.write_text(_json.dumps(settings))


def _guarded(name) -> bool:
    import json as _json
    path = store.path("settings", f"{name}.json")
    return any(caps.get("heavy")._is_guard(e) for e in _json.loads(path.read_text())["hooks"]["PreToolUse"])


class WorkerTests(RelaunchCase):
    def test_an_older_worker_comes_back_with_the_heavy_guard_in_its_settings(self):
        self.fleet()
        _strip_heavy_guard("w1")
        self.assertFalse(_guarded("w1"))
        code, out = self.run_cli("w1")
        self.assertEqual(code, 0, out)
        self.assertTrue(_guarded("w1"), "the settings its relaunch starts it on have the guard")
        hq_settings = store.path("settings", "hq-rex.json")
        if hq_settings.exists():
            self.assertNotIn(" hook heavy", hq_settings.read_text(), "HQ is never guarded")

    def test_a_worker_comes_back_on_its_conversation_in_its_own_window_and_the_ledger_follows(self):
        self.fleet()
        old = self.places["w1"]
        old_pid = self.pids["w1"]
        before = self.layout()
        code, out = self.run_cli("w1")
        self.assertEqual(code, 0, out)
        self.assertRegex(out, rf"w1\s+relaunched\s+on {IDS['w1']}")
        self.assertIn([old.block, "/exit"], fake._load()["typed"], "its Claude was asked to /exit in its own block")
        (label, argv, new_block), = self.launched
        self.assertEqual(label, "w1")
        self.assertEqual(argv[:3], ["/bin/sh", "-c", self.relaunch.WAITER])
        self.assertEqual(argv[-4:], [str(self.relaunch.go_file("w1")), str(store.path("run", "w1.sh")), str(old_pid),
                                     str(self.relaunch.keep_file("w1"))],
                         "the new block waits for its go (or the old Claude long gone), then becomes the launch script")
        worker = ledger.get("w1")
        self.assertEqual((worker["space"], worker["window"], worker["block"]), (old.space, old.window, new_block),
                         "the ledger has the new block, in the same window")
        self.assertEqual(self.layout(), before, "no extra block or window: the old block went, the new one took its place")
        self.assertNotIn(old.block, self.blocks(old.space))
        self.assertEqual(self.blocks(old.space)[new_block]["window"], old.window)
        words = self.exec_words("w1")
        at = words.index("--resume")
        self.assertEqual(words[at + 1], IDS["w1"])
        self.assertEqual(words[at + 2:], self.originals["w1"], "its own flags, exactly")
        self.assertNotEqual(agents.read_pid("w1"), old_pid, "only the new Claude's pid is on record")
        self.assertEqual(agents.stat_of("w1"), "S")
        status = caps.get("status").collect(["w1"])[0]
        self.assertEqual(status["block"], new_block, "`athena status` follows the new block")
        self.show(new_block, "idle", "the new block's screen\n")
        screen = io.StringIO()
        with contextlib.redirect_stdout(screen):
            caps.get("send").commands()["screen"].run(argparse.Namespace(name="w1"))
        self.assertEqual(screen.getvalue(), "the new block's screen\n", "`athena screen` follows the new block")
        self.assertEqual(ledger.get("w2")["block"], self.places["w2"].block, "w2 untouched")
        self.assertNotIn(self.places["w2"].block, [b for b, _ in fake._load()["typed"]])

    def test_a_worker_mid_turn_is_never_exited_with_if_idle(self):
        self.fleet()
        self.show(self.places["w1"].block, "working", "✻ Thinking…\n")
        code, out = self.run_cli("w1", "--if-idle")
        self.assertEqual(code, 3)
        self.assertRegex(out, r"w1\s+skipped\s+it is working")
        self.assertEqual(fake._load()["typed"], [], "nothing typed")
        self.assertEqual(self.launched, [])
        self.assertEqual(ledger.get("w1")["block"], self.places["w1"].block)

    def test_one_with_unsent_text_in_its_box_is_left_alone(self):
        self.fleet()
        self.show(self.places["w1"].block, "idle", "❯ half a thought\n")
        code, out = self.run_cli("w1", "--if-idle")
        self.assertEqual(code, 3)
        self.assertIn("unsent text", out)
        self.assertEqual(fake._load()["typed"], [])

    def test_without_if_idle_a_busy_worker_gets_time_to_go_quiet_then_is_skipped(self):
        self.fleet()
        self.show(self.places["w1"].block, "working", "✻ Thinking…\n")
        with mock.patch.object(self.relaunch, "QUIET_WAIT", 1.5):
            code, out = self.run_cli("w1")
        self.assertEqual(code, 3)
        self.assertRegex(out, r"w1\s+skipped\s+it is working")
        self.assertEqual(self.launched, [])

    def test_one_stuck_retrying_a_dead_relay_counts_as_idle_and_is_told_to_carry_on(self):
        self.fleet()
        old = self.places["w1"]
        self.show(old.block, "working", STUCK)
        code, out = self.run_cli("w1", "--if-idle")
        self.assertEqual(code, 0, out)
        self.assertIn([old.block, "esc"], fake._load()["pressed"], "its retrying turn was interrupted first")
        new_block = ledger.get("w1")["block"]
        self.assertIn([new_block, self.relaunch.CARRY_ON], fake._load()["typed"], "then told to carry on, in its new block")
        self.assertIn("told to carry on", out)

    def test_a_retired_or_unknown_worker_is_refused_with_nothing_touched(self):
        self.fleet()
        ledger.append("retire", "w2")
        code, out = self.run_cli("w2")
        self.assertEqual(code, 1)
        self.assertIn("not athena's to relaunch: retired", out)
        code, out = self.run_cli("nobody", "w1")
        self.assertEqual(code, 1)
        self.assertRegex(out, r"nobody\s+failed\s+no worker named nobody")
        self.assertRegex(out, r"w1\s+relaunched", "one bad name fails alone: the rest of the run still goes")
        self.assertNotIn(self.places["w2"].block, [b for b, _ in fake._load()["typed"]])

    def test_a_worker_retired_after_the_run_began_is_read_again_at_its_turn(self):
        self.fleet()
        found = self.relaunch.targets([], every=True)
        ledger.append("retire", "w2")  # HQ retires it while w1 is being relaunched
        outcomes = {o.name: o for o in self.relaunch.run_all(caps.CTX, found, if_idle=True)}
        self.assertEqual(outcomes["w2"].outcome, "failed")
        self.assertIn("retired", outcomes["w2"].detail)
        self.assertNotIn("w2", [label for label, _, _ in self.launched])

    def test_a_turn_begun_while_the_new_block_opened_is_not_cut(self):
        self.fleet()
        before = self.layout()

        def busy_by_then(place, cwd, argv, label, ratio=50):
            new = self.fake_split(place, cwd, argv, label, ratio)
            self.show(place.block, "working", "✻ Thinking…\n")
            return new
        with mock.patch.object(self.backend, "split", busy_by_then):
            code, out = self.run_cli("w1", "--if-idle")
        self.assertEqual(code, 3)
        self.assertRegex(out, r"w1\s+skipped\s+it is working")
        self.assertEqual(fake._load()["typed"], [], "no /exit")
        self.assertEqual(self.layout(), before, "the waiting block closed")
        self.assertEqual(ledger.get("w1")["block"], self.places["w1"].block)

    def test_one_slow_to_exit_after_exit_is_waited_on_and_its_waiting_block_kept_on_record(self):
        self.fleet()
        old = self.places["w1"]
        self.refuse_exit = True
        with mock.patch.object(self.relaunch, "EXIT_LINGER", 1):
            code, out = self.run_cli("w1")
        self.assertEqual(code, 1)
        self.assertRegex(out, r"w1\s+failed\s+its Claude still runs .* after /exit; its new block \S+ is on record")
        new_block = ledger.get("w1")["block"]
        self.assertNotEqual(new_block, old.block, "the waiting block is on record: it starts the Claude once the old one is gone")
        self.assertIn(new_block, self.blocks(old.space))
        self.assertIn(old.block, self.blocks(old.space), "the old Claude's block is left to it")
        self.assertEqual(self.launched, [])
        self.assertFalse(self.relaunch.go_file("w1").exists(), "no go was given: the waiter's own fallback starts it")
        self.assertTrue(self.relaunch.keep_file("w1").exists(), "on record, so its waiter never gives up")
        self.assertEqual(agents.read_pid("w1"), self.pids["w1"], "the running Claude's pid stays on record")

    def test_an_exit_never_seen_submitted_is_cleared_and_nothing_goes_on_record(self):
        self.fleet()
        old = self.places["w1"]
        before = self.layout()
        self.refuse_exit = True
        typed = self.backend.type

        def stays_in_box(place, text):
            typed(place, text)
            if text == "/exit":
                self.show(place.block, "idle", "❯ /exit\n")
        with mock.patch.object(self.backend, "type", stays_in_box), mock.patch.object(self.relaunch, "EXIT_LINGER", 1):
            code, out = self.run_cli("w1")
        self.assertEqual(code, 3)
        self.assertRegex(out, r"w1\s+skipped\s+/exit was typed but not seen submitted")
        self.assertIn([old.block, "ctrl+c"], fake._load()["pressed"], "the unsent /exit is cleared")
        self.assertEqual(self.layout(), before, "the waiting block closed")
        self.assertEqual(ledger.get("w1")["block"], old.block, "nothing on record changed")
        self.assertFalse(self.relaunch.keep_file("w1").exists())

    def test_a_stale_pid_file_with_its_claude_still_running_is_left_alone(self):
        self.fleet()
        agents.pid_file("w1").write_text("999")  # the pid on record isn't its Claude; the Claude still runs as pid self.pids["w1"]
        code, out = self.run_cli("w1", "--if-idle")
        self.assertEqual(code, 3)
        self.assertRegex(out, rf"w1\s+skipped\s+a Claude named w1 runs at pid {self.pids['w1']}, not the one on record")
        self.assertEqual(fake._load()["typed"], [])
        self.assertEqual(ledger.get("w1")["block"], self.places["w1"].block)

    def test_no_claude_on_record_but_its_block_still_reports_one_is_left_alone(self):
        self.fleet()
        del self.pids["w1"]
        self.ps()  # ps sees none; its block still says idle
        code, out = self.run_cli("w1", "--if-idle")
        self.assertEqual(code, 3)
        self.assertRegex(out, r"w1\s+skipped\s+no Claude of its is on record, yet its block reports idle")
        self.assertEqual(self.launched, [])

    def test_a_worker_with_no_claude_at_all_is_started_on_its_conversation_with_nothing_exited(self):
        self.fleet()
        old = self.places["w1"]
        del self.pids["w1"]
        self.ps()
        data = fake._load()
        data["spaces"][old.space]["blocks"][old.block].update(status=None, screen="$ \n")
        fake._save(data)
        code, out = self.run_cli("w1", "--if-idle")
        self.assertEqual(code, 0, out)
        self.assertNotIn([old.block, "/exit"], fake._load()["typed"], "nothing to exit")
        (label, argv, new_block), = self.launched
        self.assertEqual(argv[-2], "", "no old Claude for the waiter to watch")
        self.assertEqual(ledger.get("w1")["block"], new_block)
        self.assertNotIn(old.block, self.blocks(old.space))

    def test_the_waiter_starts_the_script_on_its_go_or_once_the_old_claude_is_long_gone(self):
        go, path, ran = self.tmp / "go file", self.tmp / "the launch.sh", self.tmp / "ran"
        path.write_text(f"echo started > '{ran}'\n")
        waiter = self.tmp / "waiter.sh"  # the same text sh -c runs, as a script file: the canary refuses sh -c in a test
        waiter.write_text(self.relaunch.WAITER.replace(f"-gt {self.relaunch.GO_WAIT}", "-gt 4")
                          .replace(f"-gt {self.relaunch.SELF_GO}", "-gt 2") + "\n")
        empty = self.tmp / "empty.sh"
        empty.write_text("")
        ended = subprocess.Popen(["/bin/sh", str(empty)])
        ended.wait()

        keep = self.tmp / "keep file"

        def wait(old_pid, timeout=10):
            return subprocess.run(["/bin/sh", str(waiter), str(go), str(path), old_pid, str(keep)], timeout=timeout).returncode
        self.assertEqual(wait(str(os.getpid())), 1, "the old Claude still runs and no go came: it gives up")
        keep.write_text("on record\n")
        with self.assertRaises(subprocess.TimeoutExpired, msg="on record: it never gives up"):
            wait(str(os.getpid()), timeout=4)
        self.assertFalse(ran.exists())
        self.assertEqual(wait(str(ended.pid)), 0, "the old Claude is long gone and no go came: it starts anyway")
        self.assertEqual(ran.read_text(), "started\n")
        self.assertFalse(keep.exists(), "used up as it starts")
        ran.unlink()
        go.write_text("go\n")
        self.assertEqual(wait(""), 0)
        self.assertEqual(ran.read_text(), "started\n")
        self.assertFalse(go.exists(), "the go is used up")

    def test_a_launch_script_that_is_not_its_launch_is_refused_before_its_claude_is_exited(self):
        self.fleet()
        store.path("run", "w1.sh").write_text("#!/bin/sh\nexec something-else\n")
        code, out = self.run_cli("w1")
        self.assertEqual(code, 1)
        self.assertIn("launch script", out)
        self.assertEqual(fake._load()["typed"], [], "never /exit'd")
        self.assertIn("w1", self.pids)

    def test_called_from_inside_the_worker_it_detaches(self):
        self.fleet()
        self.env_set("ATHENA_WORKER", "w1")
        with mock.patch.object(self.relaunch, "_detach", return_value="the log") as detach:
            code, out = self.run_cli("w1")
        self.assertEqual(code, 0)
        detach.assert_called_once_with(["w1"])
        self.assertIn("from outside this session", out)
        self.assertEqual(fake._load()["typed"], [])


class HQTests(RelaunchCase):
    def test_hq_comes_back_on_its_conversation_and_its_three_records_agree(self):
        self.fleet()
        old = self.places["athena"]
        old_pid = self.pids["athena"]
        before = self.layout()
        code, out = self.run_cli("hq")
        self.assertEqual(code, 0, out)
        self.assertRegex(out, rf"athena\s+relaunched\s+on {IDS['athena']}")
        (label, argv, new_block), = self.launched
        self.assertEqual(label, "athena")
        record = store.read_json(store.path("hq.json"))
        self.assertEqual((record["space"], record["window"], record["block"]), (old.space, old.window, new_block))
        self.assertEqual(record["session"], IDS["athena"], "hq.json takes the conversation it resumed")
        self.assertEqual(record["claude_args"], self.originals["athena"])
        pid = agents.read_pid("athena")
        self.assertNotEqual(pid, old_pid)
        started = store.read_json(store.path("hq-start.json"))
        self.assertEqual((started["pid"], started["session_id"]), (pid, record["session"]),
                         "run/athena.pid, hq-start.json and hq.json name the same Claude and conversation")
        self.assertNotIn("hq-start.json names", out)
        self.assertEqual(self.layout(), before, "no extra block or window")
        words = self.exec_words("athena")
        self.assertEqual(words[words.index("--resume") + 1], IDS["athena"])
        self.assertEqual(words.count("--resume"), 1)
        self.assertIn("ATHENA_ROLE=hq", words)
        self.assertEqual(self.hq.state(record, self.hq.alive()), "running")
        self.assertIn([new_block, self.hq.ROUTINE], fake._load()["typed"], "its routine, typed as its inbox can't be reached here")

    def test_a_stale_hq_start_is_said(self):
        self.fleet()
        self.hook = False
        code, out = self.run_cli("hq")
        self.assertEqual(code, 0)
        self.assertIn("hq-start.json names pid", out)

    def test_called_from_hq_itself_it_detaches(self):
        self.fleet()
        self.env_set("ATHENA_ROLE", "hq")
        with mock.patch.object(self.relaunch, "_detach", return_value="the log") as detach:
            code, out = self.run_cli("--all", "--if-idle")
        self.assertEqual(code, 0)
        detach.assert_called_once_with(["--all", "--if-idle"])
        self.assertEqual(self.launched, [])

    def test_the_detached_run_lets_hq_finish_the_turn_it_was_started_from_if_idle_or_not(self):
        self.fleet()
        self.env_set("ATHENA_ROLE", "hq")
        asked = []
        with mock.patch.object(self.relaunch, "relaunch", lambda ctx, t, if_idle: asked.append((t.name, if_idle))):
            self.relaunch.run_all(caps.CTX, self.relaunch.targets([], every=True), if_idle=True)
        self.assertEqual(asked, [("w1", True), ("w2", True), ("athena", False)])


class AllTests(RelaunchCase):
    def test_all_goes_one_at_a_time_hq_last(self):
        self.fleet()
        code, out = self.run_cli("--all", "--if-idle")
        self.assertEqual(code, 0, out)
        self.assertEqual([label for label, _, _ in self.launched], ["w1", "w2", "athena"])
        self.assertEqual([line.split()[0] for line in out.splitlines()], ["w1", "w2", "athena"])

    def test_all_if_idle_skips_one_mid_turn_reports_it_and_a_later_call_takes_it(self):
        self.fleet()
        self.show(self.places["w2"].block, "working", "✻ Thinking…\n")
        code, out = self.run_cli("--all", "--if-idle")
        self.assertEqual(code, 3, "a skip is said in the exit code")
        rows = {line.split()[0]: line.split()[1] for line in out.splitlines()}
        self.assertEqual(rows, {"w1": "relaunched", "w2": "skipped", "athena": "relaunched"})
        self.assertEqual([label for label, _, _ in self.launched], ["w1", "athena"])
        self.assertEqual(ledger.get("w2")["block"], self.places["w2"].block, "w2 untouched")
        self.show(self.places["w2"].block, "idle")
        code, out = self.run_cli("w2", "--if-idle")
        self.assertEqual(code, 0, out)
        self.assertEqual([label for label, _, _ in self.launched], ["w1", "athena", "w2"])
        self.assertNotEqual(ledger.get("w2")["block"], self.places["w2"].block)

    def test_names_are_taken_once_in_order_hq_last(self):
        self.fleet()
        found = self.relaunch.targets(["hq", "w2", "w1", "w2"])
        self.assertEqual([t.name for t in found], ["w2", "w1", "athena"])
        self.assertEqual([t.name for t in self.relaunch.targets(["athena"], every=True)], ["w1", "w2", "athena"])

    def test_retired_workers_are_not_in_all(self):
        self.fleet()
        ledger.append("retire", "w2")
        self.assertEqual([t.name for t in self.relaunch.targets([], every=True)], ["w1", "athena"])
