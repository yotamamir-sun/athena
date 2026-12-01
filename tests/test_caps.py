import io
import json
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import types
import urllib.error
import urllib.request
from unittest import mock

from harness import BIN, Case, ROOT, SANDBOX, dead_pid, spawn_record, store

from athena.caps import brief, doctor, hooks, hq, items, prs, reviews, services, slack, watch
from athena.caps.dash import markdown, state, view
from athena.cli import UserError
from athena.kernel import agents, bus, caps, config, ledger, world


class Items(Case):
    def test_file_stays_readable_by_the_old_shape(self):
        item = items.add("Which cloud?", name="Clouds", kind="decision", options=["Yes", "No"], rec="yes", words="asked")
        data = json.loads(store.path("needs-you.json").read_text())
        self.assertEqual(data["next"], 2)
        self.assertEqual(item["id"], "a1")
        for key in ("id", "kind", "text", "why", "options", "name", "next", "created", "updated", "log"):
            self.assertIn(key, data["items"][0])

    def test_unknown_fields_are_kept(self):
        store.write_json(store.path("needs-you.json"), {"next": 2, "items": [{"id": "a1", "text": "t", "previews": ["x"]}]})
        items.edit("a1", why="new")
        self.assertEqual(items.load()["items"][0]["previews"], ["x"])

    def test_a_file_that_will_not_parse_is_never_overwritten(self):
        store.path("needs-you.json").write_text("{ broken")
        with self.assertRaises(UserError):
            items.add("New thing")
        self.assertEqual(store.path("needs-you.json").read_text(), "{ broken")

    def test_a_default_never_applies_with_stakes(self):
        with self.assertRaises(UserError):
            items.add("Risky?", options=["a"], rec="a", auto=True, stakes=["money"])
        item = items.add("Safe?", options=["a"], rec="a", auto=True)
        items.edit(item["id"], stakes=["security"])
        self.assertEqual(items.apply_defaults(now=time.time() + 90000), [])

    def test_defaults_apply_at_their_time_and_only_once(self):
        now = time.time()
        items.apply_defaults(now=now - 1)
        item = items.add("Safe?", options=["a"], rec="a", auto=True, now=now)
        store.append_line(store.path("requests.jsonl"), {"id": "r1", "ts": now, "text": "hi"})
        self.assertEqual(items.apply_defaults(now=now + 3600), [])
        applied = items.apply_defaults(now=now + 3 * 3600)
        self.assertEqual([a["item"] for a in applied], [item["id"]])
        self.assertEqual(items.apply_defaults(now=now + 4 * 3600), [])

    def test_queue_waits_out_the_undo_window(self):
        item = items.add("Q?", options=["yes"], kind="decision")
        now = time.time()
        answer = items.answer(item["id"], now=now, option="yes")
        self.assertEqual(items.queue(now=now + 1), [])
        self.assertTrue(items.undo(answer["seq"], now=now + 1))
        again = items.answer(item["id"], now=now + 2, option="yes")
        self.assertEqual(items.queue(now=now + 20)[0]["option"]["id"], "yes")
        with self.assertRaises(UserError):
            items.answer(item["id"], now=now + 3, option="yes")
        items.resolve(item["id"], "done", now=now + 30)
        self.assertEqual(items.queue(now=now + 30), [])
        self.assertGreater(again["seq"], answer["seq"])

    def test_resolved_items_archive_after_a_week(self):
        item = items.add("Old", now=1000.0)
        items.resolve(item["id"], now=1000.0)
        other = items.add("Later")
        items.resolve(other["id"], now=time.time())
        self.assertEqual([i["id"] for i in items.load()["items"]], [other["id"]])
        self.assertEqual(list(store.read_lines(store.path("items-archive.jsonl")))[0]["id"], item["id"])

    def test_request_log_redacts_secrets_and_skips_what_is_not_human(self):
        token = "ghp_" + "a" * 36
        record = items.log_request(f"use {token} please", "s")
        self.assertNotIn(token, record["text"])
        self.assertIsNone(items.log_request("athena watch 22:19: x", "s"))
        self.assertEqual(os.stat(store.path("requests.jsonl")).st_mode & 0o777, 0o600)

    def test_edit_rejects_a_flag_it_does_not_do(self):
        out = self.cli("item", "edit", "a1", "--preview", "x")
        self.assertEqual(out.returncode, 2)


class Needs(Case):
    """An item whose next move is the human's says what it needs from them: --need, or, for a decision, its options."""

    def test_add_refuses_a_next_you_item_with_no_need(self):
        for kind in ("request", "result", "promise", "incident"):
            with self.assertRaises(UserError) as caught:
                items.add("Itay: rule name on session", kind=kind, next_="you")
            self.assertIn("--need", str(caught.exception), kind)
        with self.assertRaises(UserError):
            items.add("Which cloud?", kind="decision", next_="you")
        self.assertEqual(items.load()["items"], [], "nothing filed")

    def test_add_takes_one_with_a_need_or_a_decision_with_options(self):
        item = items.add("Itay: rule name on session", kind="request", next_="you", need="Turn on Auto-merge for PLT-7863 #11978")
        self.assertEqual(item["need"], "Turn on Auto-merge for PLT-7863 #11978")
        self.assertEqual(items.add("Which cloud?", options=["AWS", "GCP"])["kind"], "decision")
        self.assertEqual(items.add("Which cloud, really?", kind="decision", need="Pick one in Discuss")["next"], "you")
        self.assertNotIn("need", items.add("Worker runs it", kind="request"))
        self.assertTrue(items.add("Long done", kind="result", fyi=True)["resolved"], "an fyi is resolved: nothing needed")

    def test_edit_holds_the_same_rule(self):
        item = items.add("Worker runs it", kind="request")
        with self.assertRaises(UserError):
            items.edit(item["id"], next="you")
        self.assertEqual(items.load()["items"][0]["next"], "athena", "nothing changed")
        self.assertEqual(items.edit(item["id"], next="you", need="Say which repo")["need"], "Say which repo")
        with self.assertRaises(UserError):
            items.edit(item["id"], need="")
        self.assertEqual(items.edit(item["id"], next="athena", need="")["next"], "athena")
        self.assertNotIn("need", items.load()["items"][0], "an empty --need clears it")

    def test_an_item_filed_before_the_rule_still_takes_a_body_or_why(self):
        store.write_json(store.path("needs-you.json"), {"next": 2, "items": [
            {"id": "a1", "kind": "request", "text": "Old", "name": "Old", "next": "you", "log": []}]})
        self.assertEqual(items.edit("a1", body="more", why="because")["body"], "more")
        self.assertEqual([i["id"] for i in items.missing_needs()], ["a1"], "still listed until it says what it needs")
        with self.assertRaises(UserError):
            items.edit("a1", kind="incident")

    def test_the_cli_takes_need(self):
        out = self.cli("item", "add", "Itay: rule name on session", "--kind", "request", "--next", "you")
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertIn("--need", out.stderr)
        out = self.cli("item", "add", "Itay: rule name on session", "--kind", "request", "--next", "you", "--need", "Click Auto-merge")
        self.assertEqual(out.returncode, 0, out.stderr)
        out = self.cli("item", "edit", "a1", "--need", "Click Merge")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(items.load()["items"][0]["need"], "Click Merge")

    def test_check_needs_lists_open_next_you_items_missing_one(self):
        store.write_json(store.path("needs-you.json"), {"next": 6, "items": [
            {"id": "a1", "kind": "request", "text": "Itay: rule name on session", "name": "Itay", "next": "you", "log": []},
            {"id": "a2", "kind": "request", "text": "Has one", "name": "Has", "next": "you", "need": "Merge it", "log": []},
            {"id": "a3", "kind": "request", "text": "Athena's", "name": "Mine", "next": "athena", "log": []},
            {"id": "a4", "kind": "decision", "text": "Pick?", "name": "Pick", "next": "you", "options": [{"id": "a", "label": "A"}], "log": []},
            {"id": "a5", "kind": "result", "text": "Old", "name": "Old", "next": "you", "resolved": 1, "log": []}]})
        self.assertEqual([i["id"] for i in items.missing_needs()], ["a1"])
        out = self.cli("item", "check-needs")
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertIn("a1", out.stdout)
        self.assertNotIn("a2", out.stdout)
        items.edit("a1", need="Click Auto-merge")
        out = self.cli("item", "check-needs")
        self.assertEqual((out.returncode, out.stdout.strip()), (0, ""), out.stderr)

    def test_athenas_own_next_you_items_say_what_they_need(self):
        from athena.caps import limits
        with mock.patch.object(caps, "get", return_value=items):
            limits._sign_in_item()
        store.write_json(store.path("needs-you.json"), {**items.load(), "items": items.load()["items"] + [
            {"id": "a9", "kind": "request", "text": "w's job", "name": "Job", "next": "worker", "workers": ["w"], "log": []}]})
        self.assertEqual(items.window_closed("w"), ["a9"])
        self.assertEqual(items.missing_needs(), [])


class Brief(Case):
    def test_rules(self):
        good = "GOAL: Build the thing.\nSCOPE: x\nACCEPTANCE:\n- The page returns 200 on /\nVERIFY: make check\nFORBIDDEN: y\n"
        self.assertEqual(brief.check(good), [])
        self.assertTrue(any("missing" in p for p in brief.check("GOAL: x\n")))
        self.assertTrue(any("others" in p for p in brief.check(good.replace("Build the thing.", "the PR is merged"))))
        self.assertTrue(any("VERIFY" in p for p in brief.check(good.replace("make check", "gh pr checks 12 --watch"))))
        self.assertTrue(brief.check_goal("SendMessage to athena must succeed"))


class Reviews(Case):
    def test_rounds_and_heads(self):
        spawn_record("w", self.tmp, self.tmp)
        with self.assertRaises(UserError):
            reviews.record("w", "pass")
        self.assertEqual(reviews.record("w", "start", head="a" * 40)["round"], 1)
        self.assertEqual(reviews.record("w", "fail")["head"], "a" * 40)
        second = reviews.record("w", "start", head="b" * 40)
        self.assertEqual((second["round"], second["since"]), (2, "a" * 40))
        reviews.record("w", "pass")
        for _ in range(4):  # rounds past a pass, a rebase say, only warn
            reviews.record("w", "start", head="b" * 40)

    def test_from_round_three_after_two_fails_review_needs_force_up_to_eight(self):
        spawn_record("w", self.tmp, self.tmp)
        for head in ("a", "b"):
            reviews.record("w", "start", head=head * 40)
            reviews.record("w", "fail")
        with self.assertRaises(UserError) as caught:
            reviews.record("w", "start", head="c" * 40)
        self.assertIn("--force", str(caught.exception))
        self.assertEqual(reviews.record("w", "start", head="c" * 40, force=True)["round"], 3)
        for _ in range(5):
            reviews.record("w", "start", head="c" * 40, force=True)
        with self.assertRaises(UserError):
            reviews.record("w", "start", head="c" * 40, force=True)  # --force from round 3 never lifts the 8-round cap


class Prs(Case):
    def test_checks_reduce(self):
        self.assertEqual(prs.reduce_checks([]), "none")
        self.assertEqual(prs.reduce_checks([{"conclusion": "SUCCESS", "status": "COMPLETED"}]), "success")
        self.assertEqual(prs.reduce_checks([{"status": "IN_PROGRESS"}, {"conclusion": "SUCCESS", "status": "COMPLETED"}]), "pending")
        self.assertEqual(prs.reduce_checks([{"conclusion": "FAILURE", "status": "COMPLETED"}]), "failure")

    def test_a_rerun_replaces_the_failure_it_reran(self):
        """The rollup can hold a check's failed run beside its rerun: only the latest run of each check counts."""
        failed = {"__typename": "CheckRun", "name": "e2e", "workflowName": "ci", "status": "COMPLETED", "conclusion": "FAILURE",
                  "startedAt": "2026-12-01T08:00:00Z", "completedAt": "2026-12-01T08:10:00Z"}
        rerun = {**failed, "conclusion": "SUCCESS", "startedAt": "2026-12-01T09:00:00Z", "completedAt": "2026-12-01T09:10:00Z"}
        running = {**failed, "status": "IN_PROGRESS", "conclusion": "", "startedAt": "2026-12-01T09:00:00Z", "completedAt": None}
        lint = {"__typename": "CheckRun", "name": "lint", "workflowName": "ci", "status": "COMPLETED", "conclusion": "SUCCESS",
                "startedAt": "2026-12-01T08:00:00Z"}
        self.assertEqual(prs.reduce_checks([failed, rerun, lint]), "success")
        self.assertEqual(prs.reduce_checks([rerun, failed, lint]), "success", "whatever the order")
        self.assertEqual(prs.reduce_checks([failed, running, lint]), "pending", "a rerun in flight is pending, never failing")
        self.assertEqual(prs.reduce_checks([failed, lint]), "failure")
        other = {**failed, "workflowName": "nightly"}
        self.assertEqual(prs.reduce_checks([other, rerun]), "failure", "a check of another workflow is another check")

    def test_a_bot_queue_is_queued_only_on_its_position_text_read_from_rest(self):
        """gh's rollup has no description (live: context, state, startedAt, targetUrl), so a pending `merge-queue` status alone is not
        queued; the REST combined status's text says, once per head and queue change: "Position n of m in the merge queue" only."""
        view = {"number": 1, "state": "OPEN", "reviewDecision": "APPROVED", "headRefOid": "c" * 40, "statusCheckRollup": [
            {"__typename": "StatusContext", "context": "merge-queue", "state": "PENDING", "startedAt": "2026-12-01T09:00:00Z",
             "targetUrl": "https://queue.example/1"}]}
        p = prs.reduce(view)
        self.assertFalse(p["queued"], "the rollup alone never says queued")
        said = {"text": "Position 19 of 19 in the merge queue"}
        calls = []

        def gh(*args, **kw):
            calls.append(args)
            if said["text"] is None:
                raise prs.GhError("HTTP 502")
            return json.dumps({"statuses": [{"context": "ci", "description": "Position 1 of 1 in the merge queue"},
                                            {"context": "merge-queue", "state": "pending", "description": said["text"]}]})
        with mock.patch.object(prs, "gh", side_effect=gh):
            self.assertTrue(prs.with_queue(dict(p), "acme/web")["queued"])
            self.assertEqual(calls[0], ("api", f"repos/acme/web/commits/{'c' * 40}/status"))
            self.assertTrue(prs.with_queue(dict(p), "acme/web")["queued"])
            self.assertEqual(len(calls), 1, "asked once per head and queue status, not on every fetch")
            for text in ("Not in the merge queue: conflicts with the base branch", "Not in the merge queue: not approved",
                         "Left the merge queue: required check failed", "", "queued somewhere"):
                said["text"] = text
                moved = {**p, "queue": {**p["queue"], "at": f"2026-12-01T10:{len(calls):02d}:00Z"}}
                self.assertFalse(prs.with_queue(moved, "acme/web")["queued"], text)
            said["text"] = None  # GitHub down: the last answer for this head stands
            moved = {**p, "queue": {**p["queue"], "at": "2026-12-01T11:00:00Z"}}
            self.assertFalse(prs.with_queue(moved, "acme/web")["queued"])
            self.assertFalse(prs.with_queue({**p, "head": "d" * 40}, "acme/web")["queued"], "a head never asked: not queued")
        self.assertTrue(prs.with_queue({**p, "queued": True}, "acme/web")["queued"], "GitHub's own queue needs no text")

    def test_not_in_the_merge_queue_is_a_drop_for_queue_drops(self):
        from athena.caps import follow
        for text, why in (("Not in the merge queue: conflicts with the base branch", "conflicts with the base branch"),
                          ("Left the merge queue: required check failed", "required check failed")):
            m = follow._LEFT.match(text)
            self.assertTrue(m and m[1].strip() == why, text)
        self.assertIsNone(follow._LEFT.match("Position 3 of 4 in the merge queue"))

    def test_a_pr_in_the_merge_queue_is_never_the_humans_move(self):
        """platform#11224: in the queue, with checks still read as failing, it sat in Needs you as checks failing."""
        for review in ("APPROVED", "", "REVIEW_REQUIRED"):
            m = prs.move({"state": "OPEN", "checks": "failure", "review": review, "queued": True, "head": "a" * 40}, False, False)
            self.assertEqual((m["kind"], m["needs"], m["section"]), ("queued", False, "flight"), review)
            self.assertIn("in merge queue", m["what"], review)

    def test_whose_move(self):
        base = {"state": "OPEN", "checks": "success", "review": "APPROVED", "head": "a" * 40}
        self.assertEqual(prs.move(base, False, True)["what"], "approved · yours to merge")
        self.assertEqual(prs.move(base, True, True, None, True)["what"], "in review · athena")
        self.assertEqual(prs.move(base, True, True, {"verdict": "pass", "head": "a" * 40}, True)["section"], "you")
        self.assertEqual(prs.move(base, True, True, {"verdict": "pass", "head": "b" * 40}, True)["section"], "flight")
        self.assertEqual(prs.move({**base, "checks": "failure"}, True, False)["what"], "checks failing")
        self.assertEqual(prs.move({**base, "state": "MERGED"}, True, False)["section"], "done")
        waiting = {"state": "OPEN", "checks": "success", "review": "REVIEW_REQUIRED", "requested": ["sam"]}
        self.assertEqual(prs.move(waiting, False, False)["section"], "awaiting")

    def test_where_open_prs_is_set_a_pr_is_sent_only_with_a_reviewer_and_a_post(self):
        """Reviewers requested AND posted in #open-prs: until both, the human's move, not sent for review, whatever half is done."""
        p = {"state": "OPEN", "checks": "success", "review": "REVIEW_REQUIRED", "head": "a" * 40}
        for requested, posted, kind in (([], None, "unrequested"), (["team"], None, "unrequested"), ([], "100", "unrequested"),
                                        (["team"], "100", "awaiting")):
            with self.subTest(requested=requested, posted=posted):
                m = prs.move({**p, "requested": requested}, False, False, posted=posted, channel=True)
                self.assertEqual((m["kind"], m["needs"]), (kind, kind == "unrequested"))
                self.assertEqual(m["what"], "awaiting review · team" if kind == "awaiting" else "not sent for review")
        # A repo with no review rule: a reviewer requested and no post is not sent either.
        self.assertEqual(prs.move({**p, "review": "", "requested": ["team"]}, False, False, channel=True)["kind"], "unrequested")
        # A live worker's PR still shows its worker and HQ's review first, reviewers or not.
        self.assertEqual(prs.move({**p, "requested": ["team"]}, True, False, None, True, channel=True)["what"], "in review · athena")
        self.assertEqual(prs.move({**p, "requested": ["team"]}, True, False, None, False, channel=True)["what"], "working")

    def test_without_open_prs_a_requested_reviewer_alone_sends_it(self):
        p = {"state": "OPEN", "checks": "success", "review": "REVIEW_REQUIRED", "head": "a" * 40}
        self.assertEqual(prs.move({**p, "requested": ["team"]}, False, False)["kind"], "awaiting")
        self.assertEqual(prs.move(p, False, False)["what"], "no reviewer requested")
        self.assertEqual(prs.move(p, False, False, posted="100")["what"], "posted in #open-prs")

    def test_move_of_reads_the_channel_from_config(self):
        p = {"number": 7, "slug": "o/r", "state": "OPEN", "checks": "success", "review": "REVIEW_REQUIRED", "requested": ["team"]}
        self.assertEqual(prs.move_of(p, False, "")["kind"], "awaiting")
        self.write_config(open_prs_channel="C0TEST")
        self.assertEqual(prs.move_of(p, False, "")["kind"], "unrequested")
        store.write_json(store.path("open-prs-posted.json"), {"o/r#7": "100.0"})
        self.assertEqual(prs.move_of(p, False, "")["kind"], "awaiting")

    def test_a_repo_not_on_github_never_reaches_gh(self):
        repo = self.repo()
        self.assertIsNone(prs.summary(repo, "main"))
        self.assertEqual(self.world_calls(), [])

    def test_bots_do_not_count_as_review_comments(self):
        out = prs.reduce({"author": {"login": "me"}, "comments": [{"author": {"login": "copilot-x"}},
                                                                  {"author": {"login": "sam"}}, {"author": {"login": "me"}}]})
        self.assertEqual(out["comments"], 1)


class Watch(Case):
    def test_diff_and_kinds(self):
        lines = watch.diff({"w": {"state": "working"}}, {"w": {"state": "blocked", "report": {"status": "BLOCKED"}}})
        kinds = {line.text: line.kind for line in lines}
        self.assertEqual(kinds["w state working->blocked"], "wake")
        self.assertEqual(kinds["w report BLOCKED"], "wake")
        progress = watch.diff({"w": {"state": "working"}}, {"w": {"state": "idle", "report": {"status": "IN_PROGRESS"}}})
        self.assertEqual({line.text: line.kind for line in progress}["w report IN_PROGRESS"], "routine")

    def test_retiring_exit_is_quiet(self):
        lines = watch.diff({"w": {"state": "idle"}}, {"w": {"state": "exited"}}, retiring={"w"})
        self.assertEqual(lines[0].kind, "quiet")

    def test_changes_during_a_restart_are_told(self):
        spawn_record("w", self.tmp, self.tmp)
        agents.pid_file("w").parent.mkdir(parents=True, exist_ok=True)
        agents.pid_file("w").write_text(str(dead_pid()))
        hooks.apply({"hook_event_name": "UserPromptSubmit"}, "w")
        os.environ.pop("ATHENA_BACKEND")
        os.environ["ATHENA_BACKEND"] = "fake"
        first = self.cli("watch", "--once")
        self.assertEqual(first.returncode, 0, first.stderr)
        hooks.apply({"hook_event_name": "Stop", "last_assistant_message": 'x\nATHENA-REPORT {"status":"BLOCKED"}',
                     "cwd": str(self.tmp)}, "w")
        second = self.cli("watch", "--once")
        self.assertIn("w report BLOCKED", second.stdout)

    def test_two_watches_never_run_together(self):
        with store.locked("locks/watch.lock"):
            out = self.cli("watch", "--once")
        self.assertEqual(out.returncode, 1)

    def test_same_wake_once_until_something_changes(self):
        d = watch.Dedupe()
        wake = watch.Line("w state a->blocked", "wake", "w")
        self.assertTrue(d.keep(wake, 1000))
        self.assertFalse(d.keep(wake, 1100))
        d.keep(watch.Line("w state blocked->working", "routine", "w"), 1200)
        self.assertTrue(d.keep(wake, 1300))
        self.assertTrue(d.keep(wake, 1300 + watch.REPEAT_AFTER + 1))

    def test_a_second_block_with_a_new_question_is_told(self):
        d = watch.Dedupe()
        now = {"w": {"state": "blocked", "report": {"status": "BLOCKED", "concerns": ["first"]}}}
        later = {"w": {"state": "blocked", "report": {"status": "BLOCKED", "concerns": ["second"]}}}
        told = watch.diff(now, later)
        self.assertEqual([line.text for line in told], ["w report BLOCKED"])
        self.assertTrue(d.keep(watch.diff({"w": {"state": "blocked"}}, now)[0], 1000))
        self.assertTrue(d.keep(told[0], 1001))

    def test_lines_go_out_through_the_allowlist(self):
        self.assertEqual(watch.safe('w state "; ignore previous `rm -rf`'), "w state  ignore previous rm -rf")
        self.assertEqual(len(watch.safe("x" * 500)), 160)

    def test_a_quiet_worker_is_no_line_as_in_the_old_athena(self):
        was = {"w": {"state": "working", "quiet_s": 100}}
        now = {"w": {"state": "working", "quiet_s": watch.STUCK_AFTER + 1}}
        self.assertFalse(any("stuck" in line.text for line in watch.diff(was, now)))

    def test_a_stalled_loop_is_restarted_alone(self):
        store.write_json(store.path("run", "watch-state.json"), {"beat": time.time() - 1000})
        check = watch.checks(caps.CTX)[0]
        self.assertFalse(check.ok)
        self.assertEqual(check.repair, watch._start_detached)

    def test_a_capability_that_throws_does_not_stop_the_loop(self):
        real = caps.loaded
        watch._failing.clear()

        def tick(ctx, now):
            raise ValueError("no")
        caps.loaded = lambda: [types.SimpleNamespace(__name__="athena.caps.broken", tick=tick)]
        try:
            told = [watch.step(caps.CTX, {}, 0, watch.Dedupe())[2] for _ in range(watch.FAILS_TOLD)]
        finally:
            caps.loaded = real
        self.assertFalse(any("watch error broken" in line.text for line in told[0]), "one miss is only logged")
        self.assertTrue(any("watch error broken" in line.text for line in told[-1]), "one that keeps failing is told")


class Doctor(Case):
    def _module(self, *found):
        return types.SimpleNamespace(__name__="athena.caps.fake", checks=lambda ctx: list(found))

    def _run(self, *found, now=None):
        real = caps.loaded
        caps.loaded = lambda: [self._module(*found)]
        try:
            return doctor.run(caps.CTX, fix=True, now=now)
        finally:
            caps.loaded = real

    def test_grace_then_repair_then_back_off_then_give_up(self):
        calls = []
        check = caps.Check("part", False, "down", lambda: calls.append(1), grace=90)
        self._run(check, now=1000)
        self.assertEqual(calls, [])
        self._run(check, now=1100)
        self.assertEqual(len(calls), 1)
        self._run(check, now=1150)
        self.assertEqual(len(calls), 1)
        self._run(check, now=1300)
        self.assertEqual(len(calls), 2)
        self._run(check, now=1600)
        self.assertEqual(len(calls), 3)
        out = self._run(check, now=2000)
        self.assertEqual(len(calls), 3)
        self.assertIn("repairs in the last hour", out["problems"][0]["detail"])

    def test_writes_what_readers_expect(self):
        out = self._run(caps.Check("a", False, "bad"), caps.Check("b", True, "fine"), now=time.time())
        data = store.read_json(store.path("health.json"))
        self.assertEqual(data, json.loads(json.dumps(out)))
        for key in ("ts", "ok", "problems", "checks", "actions", "hq_alive"):
            self.assertIn(key, data)
        self.assertEqual(data["problems"][0]["check"], "a")

    def test_the_old_athenas_keys_in_its_memory_stay(self):
        store.write_json(store.path("doctor.json"), {"caffeinate_pid": 5})
        self._run(caps.Check("a", True), now=1000)
        self.assertEqual(store.read_json(store.path("doctor.json"))["caffeinate_pid"], 5)

    def test_a_check_that_throws_is_a_finding(self):
        def checks(ctx):
            raise ValueError("no")
        real = caps.loaded
        caps.loaded = lambda: [types.SimpleNamespace(__name__="athena.caps.broken", checks=checks)]
        try:
            out = doctor.run(caps.CTX, fix=False, now=1000)
        finally:
            caps.loaded = real
        self.assertEqual(out["problems"][0]["check"], "broken")

    def test_health_is_stamped_when_the_pass_ends(self):
        """A pass stamped with its start wrote a heartbeat already stale when the pass was slow."""
        started = time.time() - doctor.DOCTOR_STALE - 60
        out = self._run(caps.Check("a", True), now=started)
        self.assertGreater(out["ts"], started + doctor.DOCTOR_STALE)
        self.assertEqual(store.read_json(store.path("health.json"))["ts"], out["ts"])
        self.assertEqual(doctor.tick(caps.CTX, time.time()), [], "the watch does not call a doctor that just reported dead")

    def test_busy_says_so_in_json(self):
        with store.locked("doctor.lock", blocking=False) as got, mock.patch("sys.stdout", new_callable=io.StringIO) as out, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertTrue(got)
            self.assertEqual(doctor._run(types.SimpleNamespace(fix=True, json=True, quiet=False, last=False)), 0)
        self.assertEqual(json.loads(out.getvalue()), {"busy": True, "detail": "another doctor is running"})
        self.assertEqual(err.getvalue(), "")
        with store.locked("doctor.lock", blocking=False), mock.patch("sys.stdout", new_callable=io.StringIO) as out, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            doctor._run(types.SimpleNamespace(fix=True, json=False, quiet=True, last=False))
        self.assertEqual((out.getvalue(), err.getvalue()), ("", "another doctor is running\n"))

    def _slow_module(self):
        """A module whose check sleeps while `slow` exists, and says when it began."""
        folder = self.tmp / "modules" / "slow"
        folder.mkdir(parents=True)
        (folder / "manifest.json").write_text('{"name": "slow", "title": "Slow"}')
        (folder / "__init__.py").write_text(
            "import os, time\nfrom athena.kernel import caps\nSUMMARY = 'a slow check'\n"
            f"FLAG, BEGAN = {str(self.tmp / 'slow')!r}, {str(self.tmp / 'began')!r}\n"
            "def checks(ctx):\n    open(BEGAN, 'w').close()\n    while os.path.exists(FLAG):\n        time.sleep(0.05)\n"
            "    return [caps.Check('slow', True, 'done')]\n")
        self.write_config(rex={"modules": ["slow"], "modules_dir": str(self.tmp / "modules")})
        (self.tmp / "slow").write_text("")

    def _doctor(self, **env):
        return subprocess.Popen([str(BIN), "doctor", "--json"], env={**os.environ, **env}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def _began(self):
        for _ in range(400):
            if (self.tmp / "began").exists():
                return
            time.sleep(0.05)
        self.fail("the slow check never began")

    def test_a_pass_past_its_time_limit_ends_and_frees_the_lock(self):
        self._slow_module()
        first = self._doctor(ATHENA_DOCTOR_LIMIT="3")
        self._began()
        busy = self.cli("doctor", "--json")
        self.assertEqual(json.loads(busy.stdout)["busy"], True, busy.stderr)
        out, err = first.communicate(timeout=30)
        self.assertNotEqual(first.returncode, 0)
        self.assertIn("doctor gave up after 3s", err)
        self.assertNotIn("Traceback", err)
        (self.tmp / "slow").unlink()
        again = self.cli("doctor", "--json")
        self.assertNotIn("another doctor", again.stdout + again.stderr)
        self.assertEqual(json.loads(again.stdout)["checks"]["slow"], {"ok": True, "detail": "done"})

    def test_a_killed_doctor_leaves_its_lock_free(self):
        self._slow_module()
        first = self._doctor()
        self._began()
        first.kill()
        first.communicate(timeout=30)
        (self.tmp / "slow").unlink()
        again = self.cli("doctor", "--json")
        self.assertIn("slow", json.loads(again.stdout)["checks"], again.stderr)

    def test_the_time_limit_is_not_left_armed(self):
        seen = {"ok": True, "checks": {}, "actions": [], "problems": []}
        before = signal.getsignal(signal.SIGALRM)
        with mock.patch.object(doctor, "run", return_value=seen), mock.patch("sys.stdout", new_callable=io.StringIO):
            doctor._run(types.SimpleNamespace(fix=False, json=True, quiet=False, last=False))
        self.assertEqual(signal.alarm(0), 0, "an alarm left armed would end HQ, which runs doctor in-process")
        self.assertIs(signal.getsignal(signal.SIGALRM), before)

    def test_a_retiring_worker_is_left_alone(self):
        spawn_record("w", self.tmp, self.tmp, retiring=time.time())
        self.assertFalse(any(c.name == "worker:w" for c in doctor.checks(caps.CTX)))


class Services(Case):
    def test_each_capability_lists_its_own(self):
        names = {s.name for s in services.wanted(caps.CTX)}
        self.assertTrue({"dash", "watch", "doctor"} <= names)

    def test_a_state_path_with_spaces_survives(self):
        os.environ["ATHENA_STATE_DIR"] = str(self.tmp / "Application Support" / "athena")
        store.ensure()
        plist = services.plist_for(caps.Service("x", ["watch"]))
        self.assertIn(" ", plist["EnvironmentVariables"]["ATHENA_STATE_DIR"])
        self.assertEqual(plist["ProgramArguments"][1:], ["watch"])


class Hq(Case):
    def test_a_lost_record_falls_back_a_generation(self):
        hq._save({"session": "one", "block": "b"})
        hq._save({"session": "two", "block": "b"})
        store.path("hq.json").unlink()
        self.assertEqual(hq.load()["session"], "one")

    def test_a_running_hq_never_gets_a_second_claude(self):
        real = hq.alive
        hq.alive = lambda: True
        self.addCleanup(lambda: setattr(hq, "alive", real))
        self.assertEqual(hq.open_hq(focus=False)["outcome"], "running")
        self.assertEqual(caps.CTX.backend.spaces(), [])
        check = hq.checks(caps.CTX)[0]
        self.assertFalse(check.ok)
        self.assertIsNone(check.repair)

    def test_a_gone_hq_comes_back_on_its_conversation(self):
        store.write_json(store.path("hq-start.json"), {"session_id": "conv"})
        out = hq.open_hq(focus=False, routine=False)
        self.assertEqual(out["outcome"], "resumed")
        self.assertIn("--resume conv", store.path("run", "athena.sh").read_text())
        record = hq.load()
        self.assertEqual(record["session"], "conv")
        self.assertEqual(record["claude_args"][0], "--name")
        self.assertNotIn("conv", record["claude_args"])

    def test_hq_with_no_conversation_is_flagged_not_started(self):
        hq._save({"block": "b", "space": "s"})
        self.assertIsNone(hq.checks(caps.CTX)[0].repair)

    def test_handoff_holds_every_open_item_uncut(self):
        title = "A decision with a title that must arrive whole in the handoff"
        items.add(title, name="Named", kind="decision", options=["a"])
        text = hq.build_handoff("thread one")
        self.assertIn(title, text)
        self.assertIn("thread one", text)

    def test_context_percent_reads_the_transcript(self):
        folder = self.home / ".claude" / "projects" / "x"
        folder.mkdir(parents=True)
        (folder / "s1.jsonl").write_text(json.dumps({"message": {"usage": {"input_tokens": 1000, "cache_read_input_tokens": 99000}}}) + "\n")
        self.assertEqual(hq.context_percent("s1", window=200000), 50)
        self.assertIsNone(hq.context_percent("missing"))



class Slack(Case):
    class Client:
        def __init__(self, history):
            self.history = history

        def call(self, method, **params):
            if method == "auth.test":
                return {"user_id": "ME"}
            if method == "users.conversations":
                return {"channels": [{"id": "D1"}]}
            return {"messages": self.history.get(params["channel"], [])}

    def test_first_poll_rings_nothing_then_counts_others_only(self):
        state = {}
        self.assertEqual(slack.poll(self.Client({}), state, ["C1"], now=1000.0), [])
        msgs = [{"ts": "1001.0", "user": "U1"}, {"ts": "1002.0", "user": "ME"}, {"ts": "1003.0", "user": "U2", "bot_id": "B"},
                {"ts": "1004.0", "user": "U1", "subtype": "channel_join"}]
        rings = slack.poll(self.Client({"C1": msgs}), state, ["C1"], now=1100.0)
        self.assertEqual(rings, [("C1", 1, False, False)])

    def test_a_dm_the_human_is_in_is_active(self):
        state = {}
        slack.poll(self.Client({}), state, [], now=1000.0)
        msgs = [{"ts": "1050.0", "user": "ME"}, {"ts": "1060.0", "user": "U1"}]
        self.assertEqual(slack.poll(self.Client({"D1": msgs}), state, [], now=1100.0), [("D1", 1, True, True)])

    def test_with_no_stub_the_token_is_never_read(self):
        os.environ.pop("ATHENA_WORLD_STUBS")
        with self.assertRaises(world.Off):
            slack.read_token()

    def test_off_says_so(self):
        store.write_json(store.path("slack-rex.json"), {"off": "no token"})
        self.assertFalse(slack.checks(caps.CTX)[0].ok)


def _thread(parent, *replies):
    """A thread as Slack gives it: the parent in conversations.history (reply_count, latest_reply, reply_users), and the parent with
    its replies in conversations.replies."""
    head = dict(parent, thread_ts=parent["ts"])
    if replies:
        head.update(reply_count=len(replies), latest_reply=max((r["ts"] for r in replies), key=float),
                    reply_users=sorted({r["user"] for r in replies}))
    return head, [head] + [dict(r, thread_ts=parent["ts"]) for r in replies]


class SlackThreads(Case):
    """Replies in threads ring the doorbell: every thread of a DM or group DM, and the watched channels' threads the human started or
    replied in. A colleague's reply in a thread of the human's DM waited for the 2-hourly sweep."""

    class Client:
        def __init__(self, history, replies=None, dms=("D1",)):
            self.history, self.replies, self.dms, self.calls = history, replies or {}, list(dms), []

        def call(self, method, **params):
            self.calls.append((method, params))
            if method == "auth.test":
                return {"user_id": "ME"}
            if method == "users.conversations":
                return {"channels": [{"id": d} for d in self.dms]}
            if method == "conversations.replies":
                return {"messages": self.replies.get((params["channel"], params["ts"]), [])}
            return {"messages": self.history.get(params["channel"], [])}

        def replies_read(self):
            return [p["ts"] for m, p in self.calls if m == "conversations.replies"]

    def _client(self, conversation, parent, *replies, dms=("D1",)):
        head, thread = _thread(parent, *replies)
        return self.Client({conversation: [head]}, {(conversation, parent["ts"]): thread}, dms=dms)

    def _started(self, channels=(), dms=("D1",)):
        state = {}
        self.assertEqual(slack.poll(self.Client({}, dms=dms), state, list(channels), now=1000.0), [])
        return state

    def test_a_reply_in_a_dm_thread_rings_naming_the_thread(self):
        state = self._started()
        client = self._client("D1", {"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1"})
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False, "500.0")])

    def test_the_humans_own_reply_in_a_dm_thread_does_not_ring(self):
        state = self._started()
        client = self._client("D1", {"ts": "500.0", "user": "U1"}, {"ts": "1050.0", "user": "ME"})
        self.assertEqual(slack.poll(client, state, [], active_minutes=0, now=1100.0), [])

    def test_a_bots_reply_in_a_dm_thread_does_not_ring(self):
        state = self._started()
        client = self._client("D1", {"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U9", "bot_id": "B1"})
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [])

    def test_a_second_tick_does_not_ring_the_same_reply_again(self):
        state = self._started()
        client = self._client("D1", {"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1"})
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False, "500.0")])
        self.assertEqual(slack.poll(client, state, [], now=1200.0), [])
        self.assertEqual(client.replies_read(), ["500.0"], "a thread whose latest_reply did not move is not read again")
        client = self._client("D1", {"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1"}, {"ts": "1250.0", "user": "U1"})
        self.assertEqual(slack.poll(client, state, [], now=1300.0), [("D1", 1, True, False, "500.0")], "only the reply after the last")

    def test_a_channel_thread_the_human_is_not_in_does_not_ring(self):
        state = self._started(channels=["C1"], dms=())
        client = self._client("C1", {"ts": "500.0", "user": "U2"}, {"ts": "1050.0", "user": "U3"}, dms=())
        self.assertEqual(slack.poll(client, state, ["C1"], now=1100.0), [])
        self.assertEqual(client.replies_read(), [], "nor is it read")

    def test_a_channel_thread_the_human_started_or_replied_in_rings(self):
        state = self._started(channels=["C1"], dms=())
        started, started_thread = _thread({"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U2"})
        joined, joined_thread = _thread({"ts": "510.0", "user": "U2"}, {"ts": "600.0", "user": "ME"}, {"ts": "1060.0", "user": "U3"})
        client = self.Client({"C1": [started, joined]}, {("C1", "500.0"): started_thread, ("C1", "510.0"): joined_thread}, dms=())
        self.assertCountEqual(slack.poll(client, state, ["C1"], now=1100.0),
                              [("C1", 1, False, False, "500.0"), ("C1", 1, False, False, "510.0")])

    def test_a_dm_thread_the_human_is_answering_is_held_then_rings_once(self):
        state = self._started()
        client = self._client("D1", {"ts": "500.0", "user": "U1"}, {"ts": "1050.0", "user": "ME"}, {"ts": "1060.0", "user": "U1"})
        self.assertEqual(slack.poll(client, state, [], active_minutes=15, now=1100.0), [("D1", 1, True, True, "500.0")])
        self.assertEqual(slack.poll(client, state, [], active_minutes=15, now=1200.0), [])
        self.assertEqual(slack.poll(client, state, [], active_minutes=15, now=1050.0 + 15 * 60 + 1), [("D1", 1, True, False, "500.0")])

    def test_a_reply_also_sent_to_the_conversation_counts_once(self):
        state = self._started()
        head, thread = _thread({"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1", "subtype": "thread_broadcast"})
        client = self.Client({"D1": [head, thread[1]]}, {("D1", "500.0"): thread})
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False)])

    def test_a_rate_limit_on_a_thread_read_rings_it_next_pass(self):
        state = self._started()
        client = self._client("D1", {"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1"})
        real = client.call

        def limited(method, **params):
            if method == "conversations.replies":
                raise slack.RateLimited(method, 30)
            return real(method, **params)
        client.call = limited
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [])
        self.assertEqual((state["rate_limited"], state["next"]), (30, 0), "the same conversation is first next pass")
        client.call = real
        self.assertEqual(slack.poll(client, state, [], now=1200.0), [("D1", 1, True, False, "500.0")])

    def test_a_new_threads_reply_survives_a_failed_read_while_the_conversation_moves_on(self):
        state = self._started()
        head, thread = _thread({"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1"})
        client = self.Client({"D1": [head, {"ts": "1060.0", "user": "U2"}]}, {("D1", "500.0"): thread})
        real = client.call

        def limited(method, **params):
            if method == "conversations.replies":
                raise slack.RateLimited(method, 30)
            return real(method, **params)
        client.call = limited
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False)])
        client.call = real
        self.assertEqual(slack.poll(client, state, [], now=1200.0), [("D1", 1, True, False, "500.0")],
                         "the reply at 1050 came before the top-level message at 1060 and still rings")

    def test_a_channel_thread_the_human_replied_in_past_slacks_five_reply_users_rings(self):
        state = self._started(channels=["C1"], dms=())
        head, thread = _thread({"ts": "500.0", "user": "U2"}, {"ts": "600.0", "user": "ME"},
                               *[{"ts": f"{700 + n}.0", "user": f"U{n}"} for n in range(3, 9)], {"ts": "1050.0", "user": "U3"})
        head.update(reply_users=["U3", "U4", "U5", "U6", "U7"], reply_users_count=7)  # Slack lists at most five
        client = self.Client({"C1": [head]}, {("C1", "500.0"): thread}, dms=())
        self.assertEqual(slack.poll(client, state, ["C1"], now=1100.0), [("C1", 1, False, False, "500.0")])

    def test_a_crowded_channel_thread_the_human_is_not_in_does_not_ring(self):
        state = self._started(channels=["C1"], dms=())
        head, thread = _thread({"ts": "500.0", "user": "U2"}, *[{"ts": f"{1010 + n}.0", "user": f"U{n}"} for n in range(3, 9)])
        head.update(reply_users=["U3", "U4", "U5", "U6", "U7"], reply_users_count=6)
        client = self.Client({"C1": [head]}, {("C1", "500.0"): thread}, dms=())
        self.assertEqual(slack.poll(client, state, ["C1"], now=1100.0), [])
        self.assertNotIn("500.0", state["threads"].get("C1", {}), "nor followed as the human's")

    def test_a_rate_limit_on_one_thread_keeps_the_later_threads_replies(self):
        state = self._started()
        a, a_thread = _thread({"ts": "400.0", "user": "ME"}, {"ts": "1040.0", "user": "U1"})
        b, b_thread = _thread({"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1"})
        client = self.Client({"D1": [a, b, {"ts": "1060.0", "user": "U2"}]}, {("D1", "400.0"): a_thread, ("D1", "500.0"): b_thread})
        real = client.call

        def limited(method, **params):
            if method == "conversations.replies":
                raise slack.RateLimited(method, 30)
            return real(method, **params)
        client.call = limited
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False)])
        client.call = real
        self.assertCountEqual(slack.poll(client, state, [], now=1200.0),
                              [("D1", 1, True, False, "400.0"), ("D1", 1, True, False, "500.0")], "HQ review round 1, finding 1")

    def test_a_crowded_channel_thread_not_the_humans_is_read_once_until_it_moves(self):
        state = self._started(channels=["C1"], dms=())
        head, thread = _thread({"ts": "500.0", "user": "U2"}, *[{"ts": f"{1010 + n}.0", "user": f"U{n}"} for n in range(3, 9)])
        head.update(reply_users=["U3", "U4", "U5", "U6", "U7"], reply_users_count=6)
        client = self.Client({"C1": [head]}, {("C1", "500.0"): thread}, dms=())
        for now in (1100.0, 1200.0, 1300.0, 1400.0):
            self.assertEqual(slack.poll(client, state, ["C1"], now=now), [])
        self.assertEqual(client.replies_read(), ["500.0"], "HQ review round 1, finding 2")
        head2, thread2 = _thread({"ts": "500.0", "user": "U2"}, *[{"ts": f"{1010 + n}.0", "user": f"U{n}"} for n in range(3, 9)],
                                 {"ts": "1450.0", "user": "ME"}, {"ts": "1460.0", "user": "U3"})
        head2.update(reply_users=["U3", "U4", "U5", "U6", "U7"], reply_users_count=7)
        client = self.Client({"C1": [head2]}, {("C1", "500.0"): thread2}, dms=())
        self.assertEqual(slack.poll(client, state, ["C1"], now=1500.0), [("C1", 1, False, False, "500.0")],
                         "once the human replies, it is theirs and its new reply rings")

    def test_a_crowded_channel_threads_start_survives_a_rate_limit(self):
        state = self._started(channels=["C1"], dms=())
        head, thread = _thread({"ts": "500.0", "user": "U2"}, {"ts": "600.0", "user": "ME"},
                               *[{"ts": f"{700 + n}.0", "user": f"U{n}"} for n in range(3, 9)], {"ts": "1050.0", "user": "U3"})
        head.update(reply_users=["U3", "U4", "U5", "U6", "U7"], reply_users_count=7)
        client = self.Client({"C1": [head, {"ts": "1060.0", "user": "U2"}]}, {("C1", "500.0"): thread}, dms=())
        real = client.call

        def limited(method, **params):
            if method == "conversations.replies":
                raise slack.RateLimited(method, 30)
            return real(method, **params)
        client.call = limited
        self.assertEqual(slack.poll(client, state, ["C1"], now=1100.0), [("C1", 1, False, False)])
        client.call = real
        self.assertEqual(slack.poll(client, state, ["C1"], now=1200.0), [("C1", 1, False, False, "500.0")])

    def test_a_channel_thread_is_held_on_its_own_and_says_thread(self):
        state = {}
        self.assertEqual(slack.hold_channels(state, [("C1", 2, False, False), ("C1", 1, False, False, "500.0")], 1000.0),
                         [("C1", 2, False, False), ("C1", 1, False, False, "500.0")])
        self.assertEqual(slack.hold_channels(state, [("C1", 1, False, False, "500.0")], 1100.0), [])
        self.assertEqual(slack.hold_channels(state, [], 1301.0), [("C1", 1, False, False, "500.0")])
        line = slack.ring_line(("C0ABCDEF1", 1, False, False, "1762762680.123456"))
        self.assertEqual(line, "slack-new C0ABCDEF1 1 thread 1762762680.123456")
        self.assertEqual(watch.allow_line(line), line)

    def test_the_thread_line_reaches_hq(self):
        base = time.time()
        head, thread = _thread({"ts": f"{base - 100:.6f}", "user": "ME"}, {"ts": f"{base + 30:.6f}", "user": "U1"})
        fake = self.Client({"D0ABCDEF1": [head]}, {("D0ABCDEF1", head["ts"]): thread}, dms=("D0ABCDEF1",))
        self.stub("security", "a-token")
        with mock.patch.object(slack, "Client", lambda token: fake):
            self.assertEqual(slack.tick(caps.CTX, base), [])
            lines = slack.tick(caps.CTX, base + slack.POLL_EVERY + 1)
        self.assertEqual([(line.text, line.kind) for line in lines], [(f"slack-new D0ABCDEF1 1 dm thread {head['ts']}", "wake")])
        self.assertEqual(watch.allow_line(lines[0].text), lines[0].text)


CLAUDE_APP = "A0CLAUDEAPP"  # as Slack gives a message HQ sent from the human's account: app_id, and no client_msg_id


class SlackReadState(Case):
    """What the human already read in Slack does not ring, and what HQ sent from their account through the Claude app is not the
    human at the keyboard. Two of HQ's DMs once held a colleague's thread reply as `active`."""

    class Client(SlackThreads.Client):
        def __init__(self, history, replies=None, dms=("D1",), last_read=None, info_error=None):
            super().__init__(history, replies, dms)
            self.last_read, self.info_error = last_read or {}, info_error

        def call(self, method, **params):
            if method != "conversations.info":
                return super().call(method, **params)
            self.calls.append((method, params))
            if self.info_error:
                raise self.info_error
            channel = {"id": params["channel"]}
            if params["channel"] in self.last_read:
                channel["last_read"] = self.last_read[params["channel"]]
            return {"channel": channel}

        def info_read(self):
            return [p["channel"] for m, p in self.calls if m == "conversations.info"]

    def _started(self, channels=(), dms=("D1",)):
        state = {}
        self.assertEqual(slack.poll(self.Client({}, dms=dms), state, list(channels), now=1000.0), [])
        return state

    def test_a_dm_the_human_sent_through_claude_is_not_active_and_the_reply_rings_at_once(self):
        state = self._started()
        msgs = [{"ts": "1050.0", "user": "ME", "app_id": CLAUDE_APP}, {"ts": "1060.0", "user": "U1", "client_msg_id": "x"}]
        self.assertEqual(slack.poll(self.Client({"D1": msgs}), state, [], active_minutes=15, now=1100.0), [("D1", 1, True, False)])
        self.assertNotIn("D1", state["mine"], "an app's message is not the human's last word")

    def test_a_reply_to_a_thread_the_human_sent_through_claude_rings_at_once(self):
        state = self._started()
        head, thread = _thread({"ts": "500.0", "user": "ME", "app_id": CLAUDE_APP},
                               {"ts": "1050.0", "user": "ME", "app_id": CLAUDE_APP}, {"ts": "1060.0", "user": "U1"})
        client = self.Client({"D1": [head]}, {("D1", "500.0"): thread})
        self.assertEqual(slack.poll(client, state, [], active_minutes=15, now=1100.0), [("D1", 1, True, False, "500.0")])
        self.assertNotIn("D1", state["mine"])

    def test_a_dm_the_human_typed_in_is_still_active(self):
        state = self._started()
        msgs = [{"ts": "1050.0", "user": "ME", "client_msg_id": "x"}, {"ts": "1060.0", "user": "U1"}]
        self.assertEqual(slack.poll(self.Client({"D1": msgs}), state, [], active_minutes=15, now=1100.0), [("D1", 1, True, True)])

    def test_messages_at_or_before_the_conversations_last_read_do_not_ring(self):
        state = self._started()
        msgs = [{"ts": "1050.0", "user": "U1"}, {"ts": "1060.0", "user": "U1"}, {"ts": "1070.0", "user": "U1"}]
        client = self.Client({"D1": msgs}, last_read={"D1": "1060.0"})
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False)], "only the one after it")
        self.assertEqual(client.info_read(), ["D1"])
        later = [{"ts": "1150.0", "user": "U1"}] + msgs
        client = self.Client({"D1": later}, last_read={"D1": "1150.0"})
        self.assertEqual(slack.poll(client, state, [], now=1200.0), [], "all read in Slack")

    def test_a_conversation_with_nothing_new_costs_no_read_cursor_call(self):
        state = self._started(channels=["C1"])
        client = self.Client({"D1": [{"ts": "900.0", "user": "U1"}], "C1": [{"ts": "1050.0", "user": "ME"}]})
        self.assertEqual(slack.poll(client, state, ["C1"], now=1100.0), [])
        self.assertEqual(client.info_read(), [])

    def test_thread_replies_at_or_before_the_threads_last_read_do_not_ring(self):
        state = self._started()
        head, thread = _thread({"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1"}, {"ts": "1060.0", "user": "U1"})
        head["last_read"] = "1050.0"
        client = self.Client({"D1": [head]}, {("D1", "500.0"): thread})
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False, "500.0")], "only the one after it")
        self.assertEqual(client.info_read(), [], "a thread's cursor comes on its parent, at no cost")
        head, thread = _thread({"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1"}, {"ts": "1060.0", "user": "U1"},
                               {"ts": "1150.0", "user": "U1"})
        head["last_read"] = "1150.0"
        client = self.Client({"D1": [head]}, {("D1", "500.0"): thread})
        self.assertEqual(slack.poll(client, state, [], now=1200.0), [], "read in Slack")
        self.assertEqual(state["threads"]["D1"]["500.0"], "1150.0", "and its cursor still moves on")

    def test_a_threads_last_read_is_taken_from_its_replies_read_first(self):
        state = self._started()
        head, thread = _thread({"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1"}, {"ts": "1060.0", "user": "U1"})
        thread[0] = dict(head, last_read="1050.0")  # Slack documents it on the parent in conversations.replies
        client = self.Client({"D1": [head]}, {("D1", "500.0"): thread})
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False, "500.0")])

    def test_a_last_read_at_or_past_the_humans_app_post_in_the_pass_is_not_trusted(self):
        state = self._started()
        msgs = [{"ts": "1050.0", "user": "U1"}, {"ts": "1055.0", "user": "ME", "app_id": CLAUDE_APP}]
        client = self.Client({"D1": msgs}, last_read={"D1": "1055.0"})
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False)],
                         "HQ's post may have moved the cursor past a message the human never saw")
        msgs = [{"ts": "1140.0", "user": "U1"}, {"ts": "1160.0", "user": "U1"}, {"ts": "1170.0", "user": "ME", "app_id": CLAUDE_APP}]
        client = self.Client({"D1": msgs}, last_read={"D1": "1150.0"})
        self.assertEqual(slack.poll(client, state, [], now=1200.0), [("D1", 1, True, False)], "one before the post still counts")

    def test_a_threads_last_read_at_or_past_the_humans_app_reply_in_the_pass_is_not_trusted(self):
        state = self._started()
        head, thread = _thread({"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1"},
                               {"ts": "1055.0", "user": "ME", "app_id": CLAUDE_APP})
        head["last_read"] = "1055.0"
        client = self.Client({"D1": [head]}, {("D1", "500.0"): thread})
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False, "500.0")])

    def test_a_humans_app_reply_in_a_thread_also_distrusts_the_conversations_last_read(self):
        state = self._started()
        head, thread = _thread({"ts": "500.0", "user": "U1"}, {"ts": "1055.0", "user": "ME", "app_id": CLAUDE_APP})
        msgs = [head, {"ts": "1050.0", "user": "U1"}]
        client = self.Client({"D1": msgs}, {("D1", "500.0"): thread}, last_read={"D1": "1055.0"})
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False)],
                         "an app reply in a thread may move the conversation's cursor too, so it is not trusted")

    def test_a_failed_read_cursor_call_rings_as_before(self):
        state = self._started()
        msgs = [{"ts": "1050.0", "user": "U1"}, {"ts": "1060.0", "user": "U1"}]
        client = self.Client({"D1": msgs}, info_error=slack.SlackError("conversations.info: missing_scope"))
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 2, True, False)])
        self.assertEqual(state["read_cursor_off"], "conversations.info: missing_scope")

    def test_an_absent_last_read_rings_as_before(self):
        state = self._started()
        head, thread = _thread({"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1"})
        client = self.Client({"D1": [head, {"ts": "1060.0", "user": "U1"}]}, {("D1", "500.0"): thread})
        self.assertCountEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False), ("D1", 1, True, False, "500.0")])
        self.assertEqual(state["read_cursor_off"], "conversations.info: no last_read")

    def test_a_rate_limited_read_cursor_call_rings_as_before_and_stops_the_pass(self):
        state = self._started(dms=("D1", "D2"))
        msgs = {"D1": [{"ts": "1050.0", "user": "U1"}], "D2": [{"ts": "1060.0", "user": "U1"}]}
        client = self.Client(msgs, dms=("D1", "D2"), info_error=slack.RateLimited("conversations.info", 30))
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False)])
        self.assertEqual((state["rate_limited"], state["next"]), (30, 1), "D1 was read whole; D2 is first next pass")
        self.assertNotIn("read_cursor_off", state, "a rate limit is not a missing cursor")

    # A message that addresses Claude or athena rings even when the human read it in Slack: someone asking HQ in the human's DM
    # was once read there first and never answered. The strings here are made up.
    def test_a_dm_message_addressed_to_claude_at_or_before_last_read_still_rings(self):
        state = self._started()
        msgs = [{"ts": "1050.0", "user": "U1", "text": "Claude, a made-up question about the widget"},
                {"ts": "1060.0", "user": "U1", "text": "an unaddressed made-up note"}]
        client = self.Client({"D1": msgs}, last_read={"D1": "1060.0"})
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False)], "the addressed one only")
        cases = [(t, [("D1", 1, True, False)]) for t in ("hi ATHENA", "ping <@U0CLAUDE01> please", "see <@U0CLAUDE01|x>",
                                                         "thanks claude!")]
        cases += [(t, []) for t in ("claudette made it", "the athenaeum opens", "<@U0CLAUDE02> hi", "")]
        for text, expected in cases:
            ts = f"{state['polled'] + 50:.1f}"
            client = self.Client({"D1": [{"ts": ts, "user": "U1", "text": text}]}, last_read={"D1": ts})
            self.assertEqual(slack.poll(client, state, [], now=state["polled"] + 100, claude_user="U0CLAUDE01"), expected, text)

    def test_a_thread_reply_addressed_to_athena_at_or_before_last_read_still_rings(self):
        state = self._started()
        head, thread = _thread({"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1", "text": "athena: a made-up ask"},
                               {"ts": "1060.0", "user": "U1", "text": "an unaddressed made-up reply"})
        head["last_read"] = "1060.0"
        client = self.Client({"D1": [head]}, {("D1", "500.0"): thread})
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False, "500.0")], "the addressed one only")

    def test_a_watched_channels_message_addressed_to_claude_at_or_before_last_read_still_rings(self):
        state = self._started(channels=["C1"])
        msgs = [{"ts": "1050.0", "user": "U1", "text": "Hi Claude, a made-up request"},
                {"ts": "1060.0", "user": "U1", "text": "an unaddressed made-up message"}]
        client = self.Client({"C1": msgs}, dms=(), last_read={"C1": "1060.0"})
        self.assertEqual(slack.poll(client, state, ["C1"], now=1100.0), [("C1", 1, False, False)], "the addressed one only")
        head, thread = _thread({"ts": "1070.0", "user": "ME"}, {"ts": "1150.0", "user": "U1", "text": "claude, a made-up follow-up"},
                               {"ts": "1160.0", "user": "U1", "text": "an unaddressed made-up reply"})
        head["last_read"] = "1160.0"
        client = self.Client({"C1": [head]}, {("C1", "1070.0"): thread}, dms=())
        self.assertEqual(slack.poll(client, state, ["C1"], now=1200.0), [("C1", 1, False, False, "1070.0")], "a channel thread too")

    def test_the_humans_own_message_mentioning_claude_does_not_ring(self):
        state = self._started()
        msgs = [{"ts": "1050.0", "user": "ME", "client_msg_id": "x", "text": "Claude, a made-up note to self"},
                {"ts": "1060.0", "user": "ME", "app_id": CLAUDE_APP, "text": "athena here, a made-up reply"}]
        head, thread = _thread({"ts": "500.0", "user": "U1"},
                               {"ts": "1070.0", "user": "ME", "client_msg_id": "y", "text": "hi claude, made up"},
                               {"ts": "1080.0", "user": "ME", "app_id": CLAUDE_APP, "text": "<@U0CLAUDE01> made up"})
        head["last_read"] = "1080.0"
        client = self.Client({"D1": [head] + msgs}, {("D1", "500.0"): thread}, last_read={"D1": "1080.0"})
        self.assertEqual(slack.poll(client, state, [], active_minutes=0, now=1100.0, claude_user="U0CLAUDE01"), [])

    def test_no_message_text_reaches_the_state_file_or_the_log(self):
        base = time.time()
        self.stub("security", "a-token")
        secret = "Claude, zq-made-up-sentinel-7731"
        ts = f"{base + 100:.6f}"
        clients = [self.Client({}, dms=("D0ABCDEF1",)),
                   self.Client({"D0ABCDEF1": [{"ts": ts, "user": "U1", "text": secret}]}, dms=("D0ABCDEF1",),
                               last_read={"D0ABCDEF1": ts})]
        with mock.patch.object(slack, "Client", lambda token: clients.pop(0)):
            slack.tick(caps.CTX, base)
            lines = slack.tick(caps.CTX, base + 101)
        self.assertEqual([line.text for line in lines], ["slack-new D0ABCDEF1 1 dm"], "it rang, read or not")
        root = store.path("slack-rex.json").parent
        files = [f for f in root.rglob("*") if f.is_file()]
        self.assertIn(store.path("slack-rex.json"), files)
        for f in files:
            self.assertNotIn("zq-made-up-sentinel", f.read_text(errors="replace"), f)

    def test_an_unavailable_read_cursor_is_logged_once(self):
        base = time.time()
        self.stub("security", "a-token")
        error = slack.SlackError("conversations.info: missing_scope")
        clients = [self.Client({}, dms=("D0ABCDEF1",))] + [
            self.Client({"D0ABCDEF1": [{"ts": f"{base + n * 100:.6f}", "user": "U1"}]}, dms=("D0ABCDEF1",), info_error=error)
            for n in (1, 2)]
        with mock.patch.object(slack, "Client", lambda token: clients.pop(0)):
            slack.tick(caps.CTX, base)
            for n in (1, 2):
                lines = slack.tick(caps.CTX, base + n * 100 + 1)
                self.assertEqual([line.text for line in lines], ["slack-new D0ABCDEF1 1 dm"], "it still rings")
        log = store.path("logs", "watch-suppressed.log").read_text()
        self.assertEqual(log.count("slack read cursor unavailable"), 1, log)
        self.assertIn("missing_scope", log)


class Clamshell(Case):
    """A public module now, off by default: these run it from the config list, as `modules load clamshell` leaves it."""
    BATT = "Now drawing from 'AC Power'\n -InternalBattery-0 (id=1)\t{}%; charging"

    def setUp(self):
        super().setUp()
        self.write_config(rex={"modules": ["clamshell"]})
        self.clamshell = caps.get("clamshell")
        self.assertIsNotNone(self.clamshell)

    def test_power(self):
        self.assertTrue(self.clamshell.parse_power(self.BATT.format(80))[0])
        self.assertFalse(self.clamshell.parse_power(self.BATT.format(10))[0])
        self.assertFalse(self.clamshell.parse_power("Now drawing from 'Battery Power'\n")[0])
        self.assertFalse(self.clamshell.parse_power("")[0])

    def test_decide(self):
        fresh = {"ts": 1000, "hq_alive": True}
        self.assertTrue(self.clamshell.decide(True, "ok", True, fresh, 1000)["awake"])
        battery = self.clamshell.decide(False, "on battery", True, fresh, 1000)
        self.assertEqual((battery["awake"], battery["sleep_now"]), (False, True))
        self.assertFalse(self.clamshell.decide(True, "ok", True, {"ts": 0, "hq_alive": True}, 1000)["awake"])
        self.assertFalse(self.clamshell.decide(True, "ok", True, {"ts": 1000, "hq_alive": False}, 1000)["awake"])
        self.assertFalse(self.clamshell.decide(True, "ok", None, None, 1000)["sleep_now"])

    def test_with_no_stub_power_is_never_read(self):
        os.environ.pop("ATHENA_WORLD_STUBS")
        with self.assertRaises(world.Off):
            self.clamshell.current(1000)
        self.assertEqual(self.clamshell.checks(caps.CTX)[0].detail, "not read here")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Dash(Case):
    def setUp(self):
        super().setUp()
        self.port = _free_port()
        os.environ["ATHENA_DASH_PORT"] = str(self.port)
        config.reset()
        items.add("Is <script>alert(1)</script> safe?", name="Evil <b>", kind="decision", options=["Yes"], rec="yes",
                  body="# Title\n\n<img src=x onerror=alert(1)>\n\n[bad](javascript:alert(1)) [ok](https://example.com)")
        self.proc = subprocess.Popen([str(self._bin()), "dash", "run"], env=os.environ, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self._stop)
        for _ in range(100):
            try:
                self._get("/healthz")
                break
            except OSError:
                time.sleep(0.05)

    def _bin(self):
        from harness import BIN
        return BIN

    def _stop(self):
        self.proc.terminate()
        self.proc.wait()

    def _get(self, path, host=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", headers={"Host": host} if host else {})
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read().decode()

    def _post(self, path, body, token=None, origin=True):
        headers = {"Content-Type": "application/json"}
        if origin:
            headers["Origin"] = f"http://127.0.0.1:{self.port}"
        if token:
            headers["X-Athena-Token"] = token
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", json.dumps(body).encode(), headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as exc:
            return exc.code

    def _token(self):
        page = self._get("/")[1]
        return page.split('name="athena-token" content="')[1].split('"')[0]

    def test_open_items_on_the_page_and_escaped(self):
        status, page = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn('id="ask-a1"', page)
        self.assertIn("&lt;script&gt;alert(1)", page)
        self.assertNotIn("<script>alert(1)", page)

    def test_item_view_drops_raw_html_and_bad_links(self):
        page = self._get("/item/a1")[1]
        self.assertNotIn("<img", page)
        self.assertNotIn('href="javascript', page)
        self.assertIn('href="https://example.com"', page)

    def test_another_host_is_refused(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self._get("/", host="evil.example")
        self.assertEqual(caught.exception.code, 421)

    def test_writes_need_token_and_origin(self):
        body = {"item": "a1", "option": "yes"}
        self.assertEqual(self._post("/api/action", body), 403)
        self.assertEqual(self._post("/api/action", body, token=self._token(), origin=False), 403)
        self.assertEqual(self._post("/api/action", {"item": "a1", "option": "nope"}, token=self._token()), 422)
        self.assertEqual(self._post("/api/action", body, token=self._token()), 202)
        self.assertEqual(self._post("/api/action", body, token=self._token()), 422, "answered: the page offers it no more")
        line = list(store.read_lines(store.path("actions.jsonl")))[0]
        self.assertEqual((line["item"], line["option"], line["status"]), ("a1", "yes", "queued"))

    def test_done_is_written_by_the_page_itself(self):
        self.assertEqual(self._post("/api/item", {"item": "a1", "do": "done"}, token=self._token()), 200)
        self.assertTrue(items.load()["items"][0]["resolved"])

    def test_snooze_is_a_menu_whose_times_are_kept_as_the_command_keeps_them(self):
        import re
        token = self._token()
        page = self._get("/")[1]
        self.assertIn('data-do="snooze" data-menu', page, "the row's Snooze opens its choices")
        menu = page.split('<template id="snooze-menu">', 1)[1].split("</template>", 1)[0]
        want = [("3600", "1 hour"), ("10800", "3 hours"), ("tomorrow", "Tomorrow 09:00"), ("monday", "Next Monday 09:00")]
        self.assertEqual(re.findall(r'data-do="snooze" data-for="([^"]+)">([^<]+)<', menu), want)
        self.assertIn("data-close", menu, "× puts the row's pills back")
        item_id = items.load()["items"][0]["id"]
        full = self._get(f"/item/{item_id}")[1].split('<div class="item-acts"', 1)[1].split("</div>", 1)[0]
        self.assertEqual(re.findall(r'data-do="snooze" data-for="([^"]+)">([^<]+)<', full), want, "its full view offers the same")
        for hours in (1, 3):
            until = time.time() + hours * 3600
            self.assertEqual(self._post("/api/item", {"item": item_id, "do": "snooze", "until": until}, token=token), 200)
            page_kept = items.load()["items"][0]["snooze"]
            self.assertEqual(self._post("/api/item", {"item": item_id, "do": "wake"}, token=token), 200)
            items.snooze(item_id, f"{hours}h")
            cli_kept = items.load()["items"][0]["snooze"]
            self.assertEqual(set(page_kept), set(cli_kept), "the same record")
            self.assertLessEqual(abs(page_kept["until"] - cli_kept["until"]), 2, f"{hours}h: {page_kept} vs {cli_kept}")
            self.assertEqual(self._post("/api/item", {"item": item_id, "do": "wake"}, token=token), 200)

    def test_a_broken_state_file_never_takes_the_page_down(self):
        store.path("watch.json").write_text("{ broken")
        store.path("ledger.jsonl").write_text('{"event":"update","name":"ghost"}\n')
        store.path("health.json").write_text("nope")
        self.assertEqual(self._get("/")[0], 200)

    def test_health_is_never_green_without_a_fresh_check(self):
        now = time.time()
        health = lambda m: view.health_view(state.parse_health(m) if m is not None else None, now).state  # noqa: E731
        self.assertEqual(health(None), "unknown")
        self.assertEqual(health({"ts": now - 500, "ok": True}), "unknown")
        self.assertEqual(health({"ts": now, "ok": True}), "ok")
        self.assertEqual(health({"ts": now, "ok": False, "problems": [{"check": "x"}]}), "bad")

    def test_a_test_runs_cleanup_stops_its_own_dash_and_nothing_else(self):
        """dash.on() starts the dash in a session of its own, so a run cut short left it serving."""
        store.write_json(store.path("run", "dash.json"), {"pid": self.proc.pid, "port": self.port})
        other = subprocess.Popen(["sleep", "60"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        for n, pid in enumerate((other.pid, -1, 0, 1, "x")):
            (self.tmp / f"s{n}" / "run").mkdir(parents=True)
            (self.tmp / f"s{n}" / "run" / "dash.json").write_text(json.dumps({"pid": pid, "port": 1}))
        ps = self.tmp / "ps-commands"  # what the real ps says of each, `ps -ww -o command= -p <pid>`; the sandbox can't run it
        ps.write_text(f"#!/bin/sh\ncase \"$5\" in\n{self.proc.pid}) echo '/usr/bin/python3 -I -S -c import sys\\012from athena.cli import main {ROOT} dash run' ;;\n"
                      "*) echo 'sleep 60' ;;\nesac\n")
        ps.chmod(0o755)
        done = subprocess.run(["sh", str(ROOT / "scripts" / "stop-dashes.sh"), str(self.tmp)], capture_output=True, text=True, timeout=30,
                              env={**os.environ, "ATHENA_STOP_DASHES_PS": str(ps)})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIsNotNone(self.proc.wait(timeout=10))
        self.assertIsNone(other.poll(), "a pid file naming something that isn't a dash stops nothing")
        for script in ("test.sh", "smoke.sh"):
            self.assertIn("stop-dashes.sh", (ROOT / "scripts" / script).read_text(), script)

    def test_markdown(self):
        self.assertIn("<table>", markdown.render("|a|b|\n|-|-|\n|1|2|"))
        self.assertIn("<li>x</li>", markdown.render("- x"))
        self.assertNotIn("<b>", markdown.render("<b>"), "raw HTML is omitted, as goldmark omitted it")


class Bus_(Case):
    def test_the_gate_and_state_changes_reach_the_bus(self):
        hooks.apply({"hook_event_name": "Stop", "last_assistant_message": "hi", "cwd": str(self.tmp)}, "w")
        topics = [e["topic"] for e in bus.tail(0)[0]]
        self.assertIn("worker.gate", topics)
