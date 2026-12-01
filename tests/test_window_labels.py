"""ATHENA-LABELS: every worker's Rex window is labelled `<name> · <a few words>`, by athena itself, always.

Spawn labels the window it opens (from `--label`, else its title's first words) and keeps the words in the ledger; relaunch and a
revive after a Rex restart leave it labelled as before; the watch's sessions tick finds a live worker's window that shows only its
bare name and gives it its label back. The backend is the fake one: no live Rex window is touched.
"""
import argparse
import contextlib
import io
import time
from pathlib import Path
from unittest import mock

from harness import Case

from test_relaunch import RelaunchCase
from test_revive import NOW, ReviveCase

from athena.backends import fake
from athena.caps import hq, sessions, spawn
from athena.kernel import agents, caps, ledger


def window_of(record) -> str:
    return dict((w["id"], w["label"]) for w in caps.CTX.backend.windows(record["space"]))[record["window"]]


class Words(Case):
    def test_the_words_are_the_titles_first_few_lowercased_with_no_ticket_id(self):
        self.assertEqual(agents.window_words("Session filter on Detections page today"), "session filter on detections")
        self.assertEqual(agents.window_words("PLT-7863: Rule on session", "PLT-7863"), "rule on session")
        self.assertEqual(agents.window_words("[PLT-7863] Rule on session", "PLT-7863"), "rule on session")

    def test_a_given_label_is_taken_as_written_and_a_branch_stands_in_for_no_title(self):
        self.assertEqual(agents.window_words("Anything at all", given="  Rule  on session "), "Rule on session")
        self.assertEqual(agents.window_words(None, "PLT-7863", "yotam/plt-7863-rule-on-session"), "rule on session")
        self.assertEqual(agents.window_words(None, None, None), "")

    def test_the_label_is_the_name_and_the_words_or_the_name_alone(self):
        self.assertEqual(agents.window_label("plt-7863", {"window_words": "rule on session"}), "plt-7863 · rule on session")
        self.assertEqual(agents.window_label("old", {"title": "Fix the flaky retry loop now"}), "old · fix the flaky retry",
                         "a worker from before window labels: its title's words")
        self.assertEqual(agents.window_label("a", {"window_words": ""}), "a")
        self.assertEqual(agents.window_label("a", {"branch": "t/a"}), "a", "words that are only its name add nothing")


class Spawned(Case):
    def setUp(self):
        super().setUp()
        self.write_config(worktree_root=str(self.tmp / "wt"))

    def _spawn(self, repo, name, **kw):
        spawn.spawn(caps.CTX, repo, f"t/{name}", name, prompt="hi", timeout=0.1, fetch=False, **kw)
        return ledger.get(name)


class Spawn(Spawned):
    def test_spawn_labels_each_window_it_opens_and_keeps_the_words_in_the_ledger(self):
        repo = self.repo("proj")
        a = self._spawn(repo, "a", title="Session filter on Detections", linear="PLT-1")
        b = self._spawn(repo, "b", title="PLT-2: Rule on session", linear="PLT-2")
        self.assertEqual(a["space"], b["space"], "both in the repo's session: one made with it, one a new window")
        self.assertEqual(window_of(a), "a · session filter on detections")
        self.assertEqual(window_of(b), "b · rule on session")
        self.assertEqual((a["window_words"], b["window_words"]), ("session filter on detections", "rule on session"))
        self.assertEqual(caps.CTX.backend.block_label(agents.place_of(a)), "a", "its block keeps its bare name: ids check by it")

    def test_label_wins_over_the_title(self):
        c = self._spawn(self.repo("proj"), "c", title="A long title nobody wants on a tab", window_words="rule on session")
        self.assertEqual(window_of(c), "c · rule on session")
        self.assertEqual(c["window_words"], "rule on session")

    def test_the_cli_passes_label_through(self):
        parser = argparse.ArgumentParser()
        command = spawn.commands()["spawn"]
        command.configure(parser)
        args = parser.parse_args(["--repo", "r", "--branch", "t/x", "--name", "x", "--prompt", "hi", "--label", "rule on session"])
        with mock.patch.object(spawn, "spawn", return_value={"label": "x", "path": "p", "pending": False}) as called, \
                contextlib.redirect_stdout(io.StringIO()):
            command.run(args)
        self.assertEqual(called.call_args.kwargs["window_words"], "rule on session")


class Watch(Spawned):
    def test_a_live_workers_bare_window_gets_its_label_back_once_and_a_persons_label_stays(self):
        repo = self.repo("proj")
        a = self._spawn(repo, "a", title="Rule on session")
        b = self._spawn(repo, "b", title="Session filter")
        hq.open_hq(focus=False, routine=False)
        hq_record = hq.load()
        caps.CTX.backend.label(agents.place_of(a), window="a")  # bare: made before window labels, or a relaunch left it so
        caps.CTX.backend.label(agents.place_of(b), window="b: mine")  # a person's
        later = time.time() + 60
        lines = sessions.tick(caps.CTX, later)
        self.assertEqual(window_of(a), "a · rule on session")
        self.assertEqual(window_of(b), "b: mine", "a label a person gave is theirs")
        self.assertEqual(window_of(hq_record), "athena", "HQ's window is not a worker's")
        said = [line.text for line in lines if "relabelled" in line.text]
        self.assertEqual(said, ["window 'a' relabelled 'a · rule on session'"])
        self.assertEqual([l for l in sessions.tick(caps.CTX, later + 60) if "relabelled" in l.text], [], "said once")

    def test_a_retired_workers_window_and_rex_failing_are_left(self):
        a = self._spawn(self.repo("proj"), "a", title="Rule on session")
        caps.CTX.backend.label(agents.place_of(a), window="a")
        with mock.patch.object(type(caps.CTX.backend), "label", side_effect=OSError("rex gone")):
            lines = sessions.tick(caps.CTX, time.time() + 60)
        self.assertFalse([l for l in lines if "relabelled" in l.text])
        ledger.append("retire", "a")
        sessions.tick(caps.CTX, time.time() + 120)
        self.assertEqual(window_of(a), "a", "not a live worker's")


class Docs(Case):
    ROOT = Path(__file__).resolve().parent.parent

    def test_commands_and_the_skill_say_spawn_labels_the_window_itself(self):
        commands = (self.ROOT / "docs" / "commands.md").read_text()
        self.assertIn('## `athena spawn --label "<2-4 words>"`', commands)
        self.assertIn("Spawn labels the worker's Rex window itself", commands)
        skill = (self.ROOT / "plugin" / "skills" / "athena" / "SKILL.md").read_text()
        launch = skill[skill.index("### 2b. Launch"):skill.index("## 3. Reacting")]
        self.assertIn("**The window label is spawn's.**", launch)
        self.assertIn("that standing order is retired", launch)
        self.assertIn('[--label "<2-4 words>"]', launch)


class Relaunch(RelaunchCase):
    def labelled(self, name, words):
        ledger.append("update", name, window_words=words)
        self.backend.label(self.places[name], window=f"{name} · {words}")

    def test_relaunch_leaves_the_window_labelled_as_before(self):
        self.fleet()
        self.labelled("w1", "rule on session")
        code, out = self.run_cli("w1")
        self.assertEqual(code, 0, out)
        self.assertEqual(window_of(ledger.get("w1")), "w1 · rule on session")

    def test_relaunch_puts_back_a_label_its_window_had_lost(self):
        self.fleet()
        self.labelled("w1", "rule on session")
        self.backend.label(self.places["w1"], window="w1")
        code, out = self.run_cli("w1")
        self.assertEqual(code, 0, out)
        self.assertEqual(window_of(ledger.get("w1")), "w1 · rule on session")

    def test_a_new_window_when_the_old_block_is_gone_carries_the_label(self):
        self.fleet()
        self.labelled("w1", "rule on session")
        record = {**ledger.get("w1"), "name": "w1"}
        target = self.relaunch.Target("w1", self.relaunch.plan.Kind.WORKER, record)
        with mock.patch.object(self.backend, "split", side_effect=fake.BackendError("not_found", "gone")):
            place = self.relaunch._open(self.backend, target, Path("/x/w1.sh"))
        self.assertEqual(window_of({"space": place.space, "window": place.window}), "w1 · rule on session")
        self.assertEqual(self.backend.block_label(place), "w1")


class Revive(ReviveCase):
    def test_a_revived_worker_keeps_its_label_and_one_rex_left_bare_gets_it_back(self):
        self.add_hq()
        first = self.add_worker("w1", window_words="rule on session")
        self.add_worker("w2", space=first.space, window_words="session filter")
        self.backend.label(self.places["w1"], window="w1 · rule on session")
        self.backend.label(self.places["w2"], window="w2")  # a window Rex brought back bare
        self.adopt()
        self.restart()
        now = NOW + 300
        for at in range(3):
            self.tick(now + at * self.pace)
        self.assertEqual(self.typed_names(), ["athena", "w1", "w2"])
        self.assertEqual(window_of(ledger.get("w1")), "w1 · rule on session")
        self.assertEqual(window_of(ledger.get("w2")), "w2 · session filter")
        self.assertEqual(window_of(self.hq.load()), "athena")
