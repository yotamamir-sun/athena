"""A hung gh or Slack call never holds the watch's loop past its bound: on Nov 26 a battery sleep and an intermittently hanging
network stalled it for many minutes. The child is killed, one line logged, the item skipped for the round, and the loop goes on."""
import contextlib
import io
import json
import os
import socket
import threading
import time
import types
from unittest import mock

from harness import Case, store

from athena.caps import doctor, prs, slack, watch
from athena.kernel import caps, world

MARGIN = 4.0  # seconds past a bound a round may take on a busy test machine; every fake hangs for far longer


def _once():
    out = io.StringIO()
    begun = time.monotonic()
    with contextlib.redirect_stdout(out):
        code = watch.run(mock.Mock(once=True, tagged=True, wake=False, interval=0, inbox=False, stop=False))
    return code, time.monotonic() - begun, out.getvalue()


def _beat():
    return float(store.read_dict(store.path("run", "watch-state.json")).get("beat") or 0)


def _log() -> str:
    path = store.path("logs", "watch-suppressed.log")
    return path.read_text() if path.exists() else ""


class AHungGh(Case):
    def setUp(self):
        super().setUp()
        self.pids = self.tmp / "gh-pids"
        script = self.stubs / "gh"  # `pr view` hangs far past the bound; anything else answers at once
        script.write_text('#!/bin/sh\necho "gh $*" >> "$ATHENA_WORLD_CALLS"\n'
                          f'if [ "$1 $2" = "pr view" ]; then echo $$ >> "{self.pids}"; exec sleep 60; fi\necho "[]"\n')
        script.chmod(0o755)
        bound = mock.patch.object(prs, "GH_TIMEOUT", 1)
        bound.start()
        self.addCleanup(bound.stop)

    def test_a_call_past_its_bound_is_killed_and_raises(self):
        begun = time.monotonic()
        with self.assertRaises(prs.GhError) as raised:
            prs.gh("pr", "view", "41", "--repo", "o/r", "--json", prs.FIELDS)
        self.assertLess(time.monotonic() - begun, prs.GH_TIMEOUT + MARGIN)
        self.assertIn("timed out after 1s", str(raised.exception))
        pid = int(self.pids.read_text().split()[-1])
        with self.assertRaises(ProcessLookupError, msg="the hung gh is killed, not left running"):
            os.kill(pid, 0)
        self.assertIn("gh pr view 41 timed out after 1s: killed, skipped this round", _log())

    def test_a_watch_round_ends_within_the_bound_logs_it_and_the_next_round_runs(self):
        prs.set_stack("o/r", [41])  # a stacked PR is read each fetch: `gh pr view 41 --repo o/r`
        code, took, _ = _once()
        self.assertEqual(code, 0)
        self.assertLess(took, prs.GH_TIMEOUT + MARGIN, "one round waits on gh no longer than its bound")
        self.assertIn("gh pr view 41 timed out after 1s", _log())
        first = _beat()
        self.assertTrue(first)
        code, took, _ = _once()
        self.assertEqual(code, 0)
        self.assertLess(took, prs.GH_TIMEOUT + MARGIN)
        self.assertGreater(_beat(), first, "and the next round runs")

    def test_doctor_calls_no_gh(self):
        doctor.run(caps.CTX, fix=False)
        self.assertFalse([c for c in self.world_calls() if c.startswith("gh ")], "doctor reads what the watch's fetches wrote")


class FakeSlack:
    """A loopback Slack. `answers` maps a method to its JSON; any other method's answer starts and then trickles one byte at a time,
    so no single socket read ever times out, and never ends. `broken` methods send half an answer and hang up: IncompleteRead."""

    def __init__(self, answers=None, broken=()):
        self.answers, self.broken, self.asked = dict(answers or {}), set(broken), []
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(16)
        self.port = self.server.getsockname()[1]
        self.done = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def close(self):
        self.done.set()
        self.server.close()

    def _serve(self):
        while not self.done.is_set():
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._answer, args=(conn,), daemon=True).start()

    def _answer(self, conn):
        with conn:
            try:
                method = conn.recv(65536).decode(errors="replace").split(" ")[1].split("?")[0].rsplit("/", 1)[-1]
                self.asked.append(method)
                if method in self.broken:
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n{\"ok\": tr")
                    return
                if method in self.answers:
                    body = json.dumps({"ok": True, **self.answers[method]}).encode()
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))
                    return
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100000\r\n\r\n")
                while not self.done.wait(0.2):
                    conn.sendall(b" ")
            except OSError:
                return


class AHungSlack(Case):
    def setUp(self):
        super().setUp()
        self.stub("security", "a-token")
        for name, value in (("CALL_TIMEOUT", 1), ("READ_LIMIT", 3), ("RETRIES", (0.05, 0.05))):
            patch = mock.patch.object(slack, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        door = mock.patch.object(slack.world, "require")  # the door stays shut; this Slack is on loopback
        door.start()
        self.addCleanup(door.stop)

    def serve(self, **kwargs):
        fake = FakeSlack(**kwargs)
        self.addCleanup(fake.close)
        api = mock.patch.object(slack, "API", f"http://127.0.0.1:{fake.port}/api/")
        api.start()
        self.addCleanup(api.stop)
        return fake

    def test_a_watch_round_ends_within_the_bound_logs_it_and_the_next_round_runs(self):
        fake = self.serve()  # auth.test, the pass's first call, hangs
        code, took, out = _once()
        self.assertEqual(code, 0)
        self.assertLess(took, slack.CALL_TIMEOUT + MARGIN, "one round waits on Slack no longer than its bound")
        self.assertEqual(fake.asked, ["auth.test"])
        self.assertIn("slack auth.test timed out after 1s: skipped this round", _log())
        self.assertNotIn("watch error", out)
        first = _beat()
        code, took, _ = _once()
        self.assertEqual(code, 0)
        self.assertGreater(_beat(), first, "and the next round runs")
        state = store.read_dict(store.path("slack-rex.json"))
        self.assertEqual(state["fails"], 1, "a timeout is a failed poll")
        self.assertEqual(slack.tick(caps.CTX, float(state["retry_at"]) + 1), [])
        self.assertEqual(fake.asked, ["auth.test", "auth.test"], "Slack is read again when it is next due")

    def test_a_slack_that_keeps_hanging_backs_off_goes_red_and_is_told_once(self):
        self.serve()
        now = time.time()
        told, waits = [], []
        for _ in range(4):
            told.append([line.text for line in slack.tick(caps.CTX, now)])
            state = store.read_dict(store.path("slack-rex.json"))
            waits.append(float(state["retry_at"]) - now)
            now = float(state["retry_at"]) + 1
        self.assertEqual(told, [[], [], ["watch error slack TimedOut"], []])
        self.assertEqual(waits, sorted(waits), "each hanging pass waits longer before the next")
        self.assertGreater(waits[-1], 600)
        with mock.patch.object(slack.time, "time", return_value=float(state["polled"]) + 601):
            check = slack.checks(caps.CTX)[0]
        self.assertFalse(check.ok, "doctor's slack check goes red while Slack hangs")

    def test_a_pass_that_hangs_midway_keeps_what_it_has_not_read_for_the_next(self):
        self.serve(answers={"auth.test": {"user_id": "ME"}, "users.conversations": {"channels": [{"id": "D0ABCDEF1"}]}})
        now = time.time()
        store.write_json(store.path("slack-rex.json"), {"polled": now - 600, "me": "ME", "seen": {"D0ABCDEF1": f"{now - 600:.6f}"}})
        begun = time.monotonic()
        self.assertEqual(slack.tick(caps.CTX, now), [])
        self.assertLess(time.monotonic() - begun, slack.CALL_TIMEOUT + MARGIN)
        state = store.read_dict(store.path("slack-rex.json"))
        self.assertEqual(state["seen"]["D0ABCDEF1"], f"{now - 600:.6f}", "the conversation that hung keeps its cursor: nothing is lost")
        self.assertEqual(state["polled"], now)
        self.assertEqual(state["fails"], 1, "a pass cut short is a failed poll, backed off")
        self.assertGreater(float(state["retry_at"]), now)
        self.assertIn("slack conversations.history timed out: the pass stopped there", _log())

    def test_the_whole_pass_is_bounded_not_only_each_call(self):
        client = slack.Client("t", limit=0.5)
        self.serve()
        begun = time.monotonic()
        with self.assertRaises(slack.TimedOut):
            client.call("auth.test")
        self.assertLess(time.monotonic() - begun, 0.5 + MARGIN)
        with self.assertRaises(slack.TimedOut):
            client.call("auth.test")

    def test_an_offline_mac_is_a_silent_backoff_however_long_it_lasts(self):
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
        closed.close()  # nothing listens: connection refused, a URLError
        with mock.patch.object(slack, "API", f"http://127.0.0.1:{port}/api/"):
            now = time.time()
            for _ in range(5):
                self.assertEqual(slack.tick(caps.CTX, now), [])
                now = float(store.read_dict(store.path("slack-rex.json"))["retry_at"]) + 1
        self.assertIn("slack read failed: auth.test: URLError", _log())

    def test_an_incomplete_read_is_retried_quietly_and_told_only_when_it_keeps_failing(self):
        fake = self.serve(broken={"auth.test"})
        now = time.time()
        told = []
        for n in range(4):
            told.append([(line.text, line.kind) for line in slack.tick(caps.CTX, now)])
            now = float(store.read_dict(store.path("slack-rex.json"))["retry_at"]) + 1
        self.assertEqual(fake.asked.count("auth.test"), 4 * (1 + len(slack.RETRIES)), "each poll tries again before it gives up")
        self.assertEqual(told, [[], [], [("watch error slack IncompleteRead", "wake")], []],
                         "a miss is only logged; the third poll running tells HQ, once")
        self.assertIn("slack read failed: auth.test: IncompleteRead", _log())
        fake.broken.clear()
        fake.answers.update({"auth.test": {"user_id": "ME"}, "users.conversations": {"channels": []}})
        self.assertEqual(slack.tick(caps.CTX, now), [])
        state = store.read_dict(store.path("slack-rex.json"))
        self.assertNotIn("fails", state)
        self.assertNotIn("told_fails", state, "a read that gets through ends the streak")


class AModuleThatRaises(Case):
    def test_it_is_logged_each_round_and_wakes_hq_only_once_it_keeps_failing(self):
        watch._failing.clear()
        real = caps.loaded

        def tick(ctx, now):
            raise ConnectionResetError("dropped")
        caps.loaded = lambda: [types.SimpleNamespace(__name__="athena.caps.flaky", tick=tick)]
        told = []
        try:
            for _ in range(4):
                _, _, lines = watch.step(caps.CTX, {}, 0, watch.Dedupe())
                told.append([line.text for line in lines if "watch error" in line.text])
        finally:
            caps.loaded = real
        self.assertEqual(told, [[], [], ["watch error flaky ConnectionResetError"], []])
        self.assertEqual(_log().count("watch error flaky ConnectionResetError"), 4)

    def told(self, every, rounds, fails_at):
        """Rounds `every` seconds apart; the module returns early in most, and raises in the rounds `fails_at` says."""
        watch._failing.clear()
        real = caps.loaded
        rounds_run = iter(range(rounds))

        def tick(ctx, now):
            if fails_at(next(rounds_run)):
                raise ConnectionResetError("dropped")
            return []
        caps.loaded = lambda: [types.SimpleNamespace(__name__="athena.caps.flaky", tick=tick)]
        start, out = time.time(), []
        try:
            for n in range(rounds):
                lines = watch.step(caps.CTX, {}, 0, watch.Dedupe(), now=start + n * every)[2]
                out += [n for line in lines if "watch error" in line.text]
        finally:
            caps.loaded = real
        return out

    def test_a_module_that_works_once_a_minute_and_keeps_failing_is_told(self):
        self.assertEqual(self.told(20, 12, lambda n: n % 3 == 0), [6], "its third failure, in round 6, two minutes on")

    def test_failing_now_and_then_is_never_told(self):
        self.assertEqual(self.told(20, 80, lambda n: n % 20 == 0), [], "a failure each six or so minutes is never a run")


class DoctorWhileTheMacSleeps(Case):
    def health(self, age, slept):
        now = time.time()
        store.write_json(store.path("health.json"), {"ts": now - age, "slept": slept})
        return now

    def test_a_sleep_gap_is_no_doctor_down(self):
        now = self.health(1000, 100.0)
        with mock.patch.object(doctor, "slept", return_value=1000.0):  # 900 of its 1000 s asleep
            self.assertEqual(doctor.tick(caps.CTX, now), [])

    def test_a_doctor_down_while_the_mac_was_awake_still_wakes_hq(self):
        now = self.health(1000, 100.0)
        with mock.patch.object(doctor, "slept", return_value=150.0):  # 950 s of it awake
            self.assertEqual([line.text for line in doctor.tick(caps.CTX, now)], ["doctor has not reported for 15 min"])

    def test_without_the_clocks_or_across_a_reboot_the_wall_clock_counts(self):
        now = self.health(1000, 5000.0)
        with mock.patch.object(doctor, "slept", return_value=10.0):  # rebooted since
            self.assertEqual([line.text for line in doctor.tick(caps.CTX, now)], ["doctor has not reported for 16 min"])
        store.path("run", "doctor-dead.json").unlink()
        store.write_json(store.path("health.json"), {"ts": now - 1000})
        self.assertEqual(len(doctor.tick(caps.CTX, now)), 1)

    def test_doctor_records_how_long_the_mac_has_slept(self):
        doctor.run(caps.CTX, fix=False)
        slept = store.read_dict(store.path("health.json")).get("slept")
        self.assertIsInstance(slept, float)
        self.assertGreaterEqual(slept, 0)
