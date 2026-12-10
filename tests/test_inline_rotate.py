"""INLINE-ROTATE: `athena hq rotate` brings the fresh HQ back in the block the old one ran in, so the old conversation stays above it
to scroll back to; when that block can't take it (gone, or its relay ended), in a new window, as before."""
import os
import signal
import subprocess
import time
from unittest import mock

from harness import Case, store

from athena.backends import fake
from athena.caps import hq
from athena.cli import UserError
from athena.kernel import agents, caps, config, inbox


class InlineRotation(Case):

    def setUp(self):
        super().setUp()
        self.write_config(hq_history_window=False)  # HQ's own block only: test_hq_history covers the window kept beside it
        self.backend = caps.CTX.backend
        self.old = self.backend.create("athena", str(self.tmp), ["/bin/sh", "athena.relay.sh"], block_label="athena",
                                       window_label="athena")
        hq._save({"space": self.old.space, "window": self.old.window, "block": self.old.block, "session": None, "cwd": str(self.tmp)})
        self.name = config.hq_name()
        self.armed_at_exit = None
        backend = type(self.backend)
        self.new_window = mock.patch.object(backend, "new_window", autospec=True, side_effect=backend.new_window).start()
        self.create = mock.patch.object(backend, "create", autospec=True, side_effect=backend.create).start()
        self.close_block = mock.patch.object(backend, "close_block", autospec=True, side_effect=backend.close_block).start()
        for patch in (mock.patch.object(hq, "_wait_quiet", return_value=True),
                      mock.patch.object(agents, "wait", return_value={"state": "idle"}),
                      mock.patch.object(inbox, "deliver")):
            patch.start()
        self.addCleanup(mock.patch.stopall)

    def exits(self, relay_takes=True):
        """The old Claude takes /exit; its relay, as `rm` in relay_script does, takes the arm when there is one."""
        def graceful_exit(backend, record, grace=8.0, stop_tasks=True):
            self.armed_at_exit = agents._armed(self.name).exists()
            if relay_takes and self.armed_at_exit:
                agents._armed(self.name).unlink()
            return True
        return mock.patch.object(agents, "graceful_exit", side_effect=graceful_exit)

    def blocks(self):
        return set(fake._load()["spaces"][self.old.space]["blocks"])

    def test_the_fresh_hq_comes_back_in_the_same_block(self):
        with self.exits(), mock.patch.object(agents, "_relay_alive", return_value=True):
            out = hq.rotate("threads")
        self.assertEqual(out["outcome"], "rotated")
        self.assertTrue(self.armed_at_exit, "armed before /exit, so the relay starts the next Claude as the old one ends")
        self.new_window.assert_not_called()
        self.create.assert_not_called()
        self.close_block.assert_not_called()
        record = hq.load()
        self.assertEqual((record["space"], record["block"], record["window"]), tuple(self.old))
        self.assertEqual(self.blocks(), {self.old.block}, "no block made, none closed")
        launch = store.path("run", f"{self.name}.sh").read_text()
        self.assertIn("ATHENA_ROLE=hq", launch)
        self.assertNotIn("--resume", launch, "the relay starts a fresh conversation")
        self.assertFalse(agents._armed(self.name).exists())

    def fell_back(self):
        self.assertEqual(len(self.new_window.call_args_list), 1)
        self.close_block.assert_called_once()
        self.assertEqual(self.close_block.call_args.args[1].block, self.old.block)
        record = hq.load()
        self.assertNotEqual(record["block"], self.old.block)
        self.assertEqual(self.blocks(), {record["block"]})
        self.assertEqual(record["window"], self.old.window, "the new HQ took the old block's place, in its window")
        self.assertEqual(list(fake._load()["spaces"][self.old.space]["windows"]), [self.old.window],
                         "the window it was started in closed with the old block")
        self.assertFalse(agents._armed(self.name).exists(), "no arm left for a relay to take later")
        self.assertIn(str(store.path("run", f"{self.name}.relay.sh")), self.new_window.call_args.args[3],
                      "the new window runs a relay, so the next rotation can stay in it")

    def test_a_block_with_no_relay_left_falls_back_to_a_new_window(self):
        with self.exits(), mock.patch.object(agents, "_relay_alive", return_value=False):
            hq.rotate("threads")
        self.assertFalse(self.armed_at_exit, "nothing armed for a relay that isn't there")
        self.fell_back()

    def test_a_fall_back_keeps_the_humans_own_blocks_beside_hq(self):
        mine = self.backend.split(self.old, str(self.tmp), ["sh"], "shell")
        with self.exits(), mock.patch.object(agents, "_relay_alive", return_value=False):
            hq.rotate("threads")
        record = hq.load()
        blocks = fake._load()["spaces"][self.old.space]["blocks"]
        self.assertEqual(set(blocks), {record["block"], mine.block})
        self.assertEqual({b["window"] for b in blocks.values()}, {self.old.window}, "HQ and the human's shell share the old window")
        self.assertEqual(fake._load()["swapped"], [[record["block"], self.old.block]])

    def test_a_gone_block_falls_back_to_a_new_window(self):
        self.backend.close_block(self.old)
        self.backend.new_window(self.old.space, str(self.tmp), ["sh"], window_label="other")  # the session itself stays
        self.close_block.reset_mock()
        self.new_window.reset_mock()
        with self.exits(), mock.patch.object(agents, "_relay_alive", return_value=True):
            hq.rotate("threads")
        self.assertFalse(self.armed_at_exit)
        self.assertEqual(len(self.new_window.call_args_list), 1)
        self.assertNotEqual(hq.load()["block"], self.old.block)

    def test_a_relay_that_ends_before_taking_the_arm_falls_back_and_withdraws_it(self):
        with self.exits(relay_takes=False), mock.patch.object(agents, "_relay_alive", side_effect=[True, False]):
            hq.rotate("threads")
        self.assertTrue(self.armed_at_exit)
        self.fell_back()

    def test_a_claude_that_does_not_exit_leaves_nothing_armed(self):
        with mock.patch.object(agents, "graceful_exit", return_value=False), mock.patch.object(agents, "_relay_alive", return_value=True):
            with self.assertRaisesRegex(UserError, "did not exit"):
                hq.rotate("threads")
        self.assertFalse(agents._armed(self.name).exists(), "a later /exit, the human's own, ends HQ as before")
        self.new_window.assert_not_called()

    def test_an_exit_that_raises_leaves_nothing_armed(self):
        for failure in (agents.Unknown("ps did not answer"), KeyboardInterrupt()):
            with mock.patch.object(agents, "graceful_exit", side_effect=failure), \
                    mock.patch.object(agents, "_relay_alive", return_value=True):
                with self.assertRaises(type(failure)):
                    hq.rotate("threads")
            self.assertFalse(agents._armed(self.name).exists(), type(failure).__name__)
        self.new_window.assert_not_called()

    def test_the_arm_names_its_rotation_and_sigterm_withdraws_it(self):
        seen = {}

        def sigterm_meanwhile(backend, record, grace=8.0, stop_tasks=True):
            seen["arm"] = agents._armed(self.name).read_text().split()
            seen["handler"] = signal.getsignal(signal.SIGTERM)
            seen["handler"](signal.SIGTERM, None)  # as a SIGTERM to the detached rotation would
        before = signal.getsignal(signal.SIGTERM)
        with mock.patch.object(agents, "graceful_exit", side_effect=sigterm_meanwhile), \
                mock.patch.object(agents, "_relay_alive", return_value=True):
            with self.assertRaises(SystemExit) as stopped:
                hq.rotate("threads")
        self.assertEqual(stopped.exception.code, 128 + signal.SIGTERM)
        self.assertEqual(seen["arm"][0], str(os.getpid()))
        self.assertLessEqual(abs(int(seen["arm"][1]) - time.time()), 5)
        self.assertFalse(agents._armed(self.name).exists(), "a later /exit, the human's own, ends HQ")
        self.assertIs(signal.getsignal(signal.SIGTERM), before, "the handler it replaced is back")
        self.new_window.assert_not_called()

    def test_an_exit_that_raises_once_the_relay_took_the_arm_still_records_and_prompts_the_new_hq(self):
        def taken_then_raises(backend, record, grace=8.0, stop_tasks=True):
            agents._armed(self.name).unlink()  # the relay took it: the old Claude exited, the next is starting
            raise agents.Unknown("ps did not answer")
        with mock.patch.object(agents, "graceful_exit", side_effect=taken_then_raises), \
                mock.patch.object(agents, "_relay_alive", return_value=True):
            out = hq.rotate("threads")
        self.assertEqual(out["outcome"], "rotated")
        record = hq.load()
        self.assertEqual((record["space"], record["block"]), (self.old.space, self.old.block))
        self.assertIsNone(record["session"])
        inbox.deliver.assert_called_once()
        self.assertIn("handoff.md", inbox.deliver.call_args.args[2])
        self.new_window.assert_not_called()
        self.close_block.assert_not_called()

    def test_the_relaunched_hqs_own_start_record_is_kept(self):
        store.write_json(store.path("hq-start.json"), {"session_id": "old"})

        def exits(backend, record, grace=8.0, stop_tasks=True):
            agents._armed(self.name).unlink()
            store.write_json(store.path("hq-start.json"), {"session_id": "new"})  # the new Claude's SessionStart, before athena looks
            return True
        with mock.patch.object(agents, "graceful_exit", side_effect=exits), mock.patch.object(agents, "_relay_alive", return_value=True):
            hq.rotate("threads")
        self.assertEqual(store.read_dict(store.path("hq-start.json")).get("session_id"), "new")


class ExitUnderARelay(Case):

    def test_the_exit_is_seen_once_the_relays_next_claude_wrote_its_own_pid(self):
        """The next Claude carries the same --name: waiting on the name alone would wait out the grace on the wrong Claude."""
        place = caps.CTX.backend.create("athena", str(self.tmp), ["sh"], block_label="athena")
        record = {"name": "athena", "space": place.space, "block": place.block}
        store.ensure("run")
        agents.pid_file("athena").write_text("100\n")

        def submitted(*_):
            agents.pid_file("athena").write_text("200\n")  # the old one exited, the relay started the next
        with mock.patch.object(agents, "stat_of", return_value="S"), mock.patch.object(agents, "typing", return_value=False), \
                mock.patch.object(type(caps.CTX.backend), "press", autospec=True, side_effect=submitted):
            self.assertTrue(agents.graceful_exit(caps.CTX.backend, record, grace=5))
        self.assertEqual(fake._load()["typed"], [[place.block, "/exit"]])


class RelayScript(Case):
    """relay_script, run by a real shell, with a stand-in launcher in place of Claude's."""

    def run_relay(self, arm=None):
        """`arm`: the arm's text, as `agents.arm` writes it ("<pid> <epoch>"), or None for no arm."""
        name = "probe"
        log = self.tmp / "runs.log"
        log.unlink(missing_ok=True)
        script = agents.relay_script(name)
        store.path("run", f"{name}.sh").write_text(f"echo run >> {log}\nexit 7\n")
        if arm is not None:
            store.write_text(agents._armed(name), arm)
        done = subprocess.run(["/bin/sh", str(script)], timeout=10)
        return done.returncode, log.read_text().splitlines()

    def dead_pid(self):
        noop = self.tmp / "noop.sh"
        noop.write_text("exit 0\n")
        done = subprocess.Popen(["/bin/sh", str(noop)])
        done.wait()
        return done.pid

    def test_with_nothing_armed_it_ends_with_its_program(self):
        self.assertEqual(self.run_relay(), (7, ["run"]))

    def test_an_arm_runs_the_launcher_again_in_the_same_process_and_is_taken(self):
        self.assertEqual(self.run_relay(f"{os.getpid()} {int(time.time())}\n"), (7, ["run", "run"]))
        self.assertFalse(agents._armed("probe").exists())

    def test_a_fresh_arm_is_taken_even_if_its_rotation_is_gone(self):
        self.assertEqual(self.run_relay(f"{self.dead_pid()} {int(time.time())}\n"), (7, ["run", "run"]))

    def test_an_older_arm_is_taken_while_its_rotation_runs(self):
        self.assertEqual(self.run_relay(f"{os.getpid()} {int(time.time()) - agents.ARM_FRESH - 60}\n"), (7, ["run", "run"]))

    def test_an_arm_a_dead_rotation_left_is_deleted_not_taken(self):
        stale = f"{self.dead_pid()} {int(time.time()) - agents.ARM_FRESH - 5}\n"
        self.assertEqual(self.run_relay(stale), (7, ["run"]), "the human's /exit ends HQ")
        self.assertFalse(agents._armed("probe").exists())

    def test_a_stale_arm_is_deleted_whoever_runs_its_pid_now(self):
        self.assertEqual(self.run_relay(f"{os.getpid()} {int(time.time()) - agents.ARM_STALE - 5}\n"), (7, ["run"]))
        self.assertFalse(agents._armed("probe").exists())

    def test_an_arm_that_names_nothing_or_comes_from_the_future_is_deleted_not_taken(self):
        now = int(time.time())
        for junk in ("", "x y\n", "08\n", "1 9999999999\n", "5 99999999999999999999\n",
                     f"{os.getpid()} {now + 3600}\n", f"{os.getpid()} 1{now}\n"):
            self.assertEqual(self.run_relay(junk), (7, ["run"]), repr(junk))
            self.assertFalse(agents._armed("probe").exists(), repr(junk))

    def test_leading_zeros_parse_as_decimal(self):
        self.assertEqual(self.run_relay(f"0{os.getpid()} 0{int(time.time()) - agents.ARM_FRESH - 60}\n"), (7, ["run", "run"]))
