"""A followed PR the bot merge queue drops: told as `left queue`, and requeued by the watch itself after a flake (sun-security/platform
#11933 sat dropped with every later head green, and nothing put it back)."""
import json
from unittest import mock

from harness import ROOT, Case, spawn_record, store

from athena.caps import follow, prs, watch
from athena.kernel import caps, config

SLUG = "sun-security/platform"
HEAD = "a" * 40
FLAKE = "Left the merge queue: a required check failed"
PR_CI_STUB = """#!/bin/sh
echo "python3 $*" >> "$ATHENA_WORLD_CALLS"
here=$(dirname "$0")
case "$*" in *--requeue*) f=requeue;; *) f=verdict;; esac
[ -f "$here/pr_ci.$f.out" ] && cat "$here/pr_ci.$f.out"
exit "$(cat "$here/pr_ci.$f.code" 2>/dev/null || echo 0)"
"""


class QueueDrops(Case):
    def setUp(self):
        super().setUp()
        script = self.stubs / "python3"
        script.write_text(PR_CI_STUB)
        script.chmod(0o755)
        self.statuses = {}  # head -> (description, created_at) of its merge-queue status
        self.ahead = 3
        self.status_reads = []
        self.pr_ci(verdict=0, requeue=0, said="REQUEUED requeue requested, the worker picks it up on its next pass")

    def pr_ci(self, verdict=None, requeue=None, said=None):
        """What the stubbed pr_ci.py says: the one-shot verdict's exit code, and --requeue's exit code and output."""
        if verdict is not None:
            (self.stubs / "pr_ci.verdict.code").write_text(str(verdict))
            word = {0: "READY", 1: "FAILING", 2: "DIRTY", 3: "NO-CHECKS", 10: "PENDING"}[verdict]
            (self.stubs / "pr_ci.verdict.out").write_text(f"VERDICT {word}\npr=41 head={HEAD[:10]}\n")
        if requeue is not None:
            (self.stubs / "pr_ci.requeue.code").write_text(str(requeue))
        if said is not None:
            (self.stubs / "pr_ci.requeue.out").write_text(said)

    def gh(self):
        def answer(*args):
            if args[0] == "api" and str(args[1]).endswith("/status"):
                head = str(args[1]).split("/")[-2]
                self.status_reads.append(head)
                found = self.statuses.get(head)
                statuses = [{"context": "merge-queue", "state": "pending", "description": found[0], "created_at": found[1]}] if found else []
                return json.dumps({"state": "pending", "statuses": statuses + [{"context": "ci/other", "state": "success"}]})
            if args[0] == "api" and "/compare/" in str(args[1]):
                return json.dumps({"ahead_by": self.ahead, "behind_by": 4})
            if args[:2] == ("api", "graphql"):
                return json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [], "pageInfo": {}}}}}})
            if args[:2] in (("run", "list"), ("search", "prs")):
                return "[]"
            raise prs.GhError(f"unexpected gh {args[:2]}")
        return mock.patch.object(prs, "gh", side_effect=answer)

    def raw(self, at="2026-12-01T09:04:12Z", head=HEAD, state="OPEN", review="APPROVED", auto=True, slug=SLUG, queue_state="PENDING"):
        """`gh pr view --json` as GitHub answers it: the merge-queue status with no description, as gh leaves it out."""
        return {"number": 41, "url": f"https://github.com/{slug}/pull/41", "state": state, "headRefOid": head, "baseRefName": "main",
                "headRefName": "t/w", "isDraft": False, "reviewDecision": review, "mergeable": "MERGEABLE",
                "autoMergeRequest": {"enabledAt": "2026-12-01T08:00:00Z"} if auto else None, "author": {"login": "me"},
                "statusCheckRollup": [{"__typename": "CheckRun", "name": "test", "conclusion": "SUCCESS", "status": "COMPLETED"},
                                      {"__typename": "StatusContext", "context": "merge-queue", "state": queue_state, "startedAt": at}]}

    def drop(self, description=FLAKE, at="2026-12-01T09:04:12Z", head=HEAD):
        self.statuses[head] = (description, at)
        return at

    def fetch(self, **raw):
        spawn_record("w1", self.tmp, self.tmp)
        pr_of = {"w1": {**prs.reduce(self.raw(**raw)), "slug": raw.get("slug", SLUG)}}
        with self.gh():
            found, lines = follow.fetch(caps.CTX, [], pr_of, follow.known(), lambda t, w="": None)
        store.write_json(store.path("run", "follow.json"), found)
        return [(line.text, line.kind) for line in lines]

    def pr_ci_calls(self):
        return [c for c in self.world_calls() if c.startswith("python3 ")]

    def requeues(self):
        return [c for c in self.pr_ci_calls() if "--requeue" in c]

    def test_the_merge_queue_status_is_read_from_the_rollup(self):
        self.assertEqual(prs.reduce(self.raw())["queue"], {"state": "PENDING", "at": "2026-12-01T09:04:12Z"})
        self.assertIsNone(prs.reduce({**self.raw(), "statusCheckRollup": []})["queue"])

    def test_a_drop_is_told_as_left_queue_and_every_line_reaches_hq_as_it_is(self):
        self.drop("Left the merge queue: conflict")
        told = self.fetch()
        self.assertEqual(told, [("w1 left queue #41: conflict", "wake")])
        for text in (told[0][0], "w1 left queue #41: requeued 1 of 2", "sun-security/platform#41 left queue #41: requeue failed · not blocked",
                     "w1 left queue #41: required check failed · dropped again after 2 requeues",
                     "w1 left queue #41: required check failed · still failing"):
            self.assertEqual(watch.allow_line(watch.safe(text)), text)
        self.assertIsNone(watch.allow_line("w1 left queue #41: Left the merge queue: rm -rf"), "never the queue's own words")

    def test_a_pr_still_queued_or_not_yet_queued_is_not_told(self):
        self.drop("In the merge queue: position 2 of 3")
        self.assertEqual(self.fetch(), [])
        self.statuses.clear()
        self.assertEqual(self.fetch(at="2026-12-01T10:00:00Z"), [])
        self.assertEqual(self.pr_ci_calls(), [])

    def test_a_merged_pr_is_not_told(self):
        self.drop()
        self.assertEqual(self.fetch(state="MERGED"), [])
        self.assertEqual(self.fetch(queue_state="SUCCESS"), [])
        self.assertEqual((self.status_reads, self.pr_ci_calls()), ([], []))

    def test_a_pr_shown_closed_whose_head_landed_is_not_told(self):
        self.drop()
        self.ahead = 0
        self.assertEqual(self.fetch(state="CLOSED"), [], "a closed PR is not followed")
        self.assertEqual(self.fetch(), [], "nor an open one whose head is on main already: the queue merged it")
        self.assertEqual(self.pr_ci_calls(), [])
        self.assertEqual(self.fetch(), [])
        self.assertEqual(len(self.status_reads), 1, "the status is read once per change, not each fetch")

    def test_a_flake_drop_whose_head_is_ready_is_requeued_once_per_drop_twice_per_head_then_wakes_hq(self):
        self.drop()
        self.assertEqual(self.fetch(), [("w1 left queue #41: requeued 1 of 2", "routine")])
        self.assertEqual(self.pr_ci_calls(), [f"python3 {follow.PR_CI.replace('~', str(self.home))} 41 --repo {SLUG} --sha {HEAD}",
                                              f"python3 {follow.PR_CI.replace('~', str(self.home))} 41 --repo {SLUG} --requeue"])
        kept = store.read_dict(store.path("run", "requeues.json"))[f"{SLUG}#41"]
        self.assertEqual((kept["head"], kept["requeues"]), (HEAD, 1), "recorded per PR and head")
        self.assertEqual(self.fetch(), [], "the same drop is requeued once")
        self.assertEqual(len(self.requeues()), 1)
        self.statuses[HEAD] = ("In the merge queue: position 1 of 1", "2026-12-01T09:10:00Z")
        self.assertEqual(self.fetch(at="2026-12-01T09:10:00Z"), [])
        self.drop(at="2026-12-01T09:30:00Z")
        self.assertEqual(self.fetch(at="2026-12-01T09:30:00Z"), [("w1 left queue #41: requeued 2 of 2", "routine")])
        self.drop(at="2026-12-01T10:00:00Z")
        self.assertEqual(self.fetch(at="2026-12-01T10:00:00Z"),
                         [("w1 left queue #41: required check failed · dropped again after 2 requeues", "wake")])
        self.assertEqual(len(self.requeues()), 2, "a third drop on the same head is HQ's")
        self.assertEqual(self.fetch(at="2026-12-01T10:00:00Z"), [], "told once")

    def test_a_new_head_starts_its_own_count(self):
        for n, at in enumerate(("2026-12-01T09:00:00Z", "2026-12-01T09:30:00Z")):
            self.drop(at=at)
            self.fetch(at=at)
        other = "b" * 40
        self.drop(at="2026-12-01T11:00:00Z", head=other)
        self.assertEqual(self.fetch(at="2026-12-01T11:00:00Z", head=other), [("w1 left queue #41: requeued 1 of 2", "routine")])

    def test_a_conflict_drop_wakes_hq_and_is_never_requeued(self):
        self.drop("Left the merge queue: conflict")
        self.assertEqual(self.fetch(), [("w1 left queue #41: conflict", "wake")])
        self.assertEqual(self.fetch(), [])
        self.assertEqual(self.pr_ci_calls(), [], "not even asked: a conflict is never a requeue")

    def test_a_drop_for_another_reason_wakes_hq_without_its_text(self):
        self.drop("Left the merge queue: stayed green without merging")
        self.assertEqual(self.fetch(), [("w1 left queue #41: another reason", "wake")])
        self.assertEqual(self.requeues(), [])

    def test_a_check_still_failing_on_the_head_wakes_hq_and_is_never_requeued(self):
        self.drop()
        self.pr_ci(verdict=1)
        self.assertEqual(self.fetch(), [("w1 left queue #41: required check failed · still failing", "wake")])
        self.assertEqual(self.fetch(), [])
        self.assertEqual(self.requeues(), [])
        self.assertEqual(len(self.pr_ci_calls()), 1)

    def test_pr_ci_crashing_is_no_failure_it_is_asked_again(self):
        self.drop()
        (self.stubs / "pr_ci.verdict.code").write_text("1")
        (self.stubs / "pr_ci.verdict.out").write_text("Traceback (most recent call last):\nRuntimeError: gh api: HTTP 502\n")
        self.assertEqual(self.fetch(), [("w1 left queue #41: required check failed · waiting for green", "routine")],
                         "exit 1 with no VERDICT line is a crash, not FAILING")
        self.pr_ci(verdict=0)
        self.assertEqual(self.fetch(), [("w1 left queue #41: requeued 1 of 2", "routine")])

    def test_a_pr_missing_from_one_fetch_keeps_its_count(self):
        self.drop()
        self.fetch()
        with self.gh():
            follow.queue_drops(prs, [], store.read_dict(store.path("run", "requeues.json")), __import__("time").time(), lambda t, w="": None)
        kept = store.read_dict(store.path("run", "requeues.json"))
        self.assertEqual(kept[f"{SLUG}#41"]["requeues"], 1, "a PR not followed this one fetch, or not reached yet, keeps its record")
        self.assertEqual(self.fetch(), [], "so the same drop is never pressed again")
        self.assertEqual(len(self.requeues()), 1)

    def test_a_dirty_head_is_a_conflict(self):
        self.drop()
        self.pr_ci(verdict=2)
        self.assertEqual(self.fetch(), [("w1 left queue #41: conflict", "wake")])
        self.assertEqual(self.requeues(), [])

    def test_a_pr_not_approved_with_auto_merge_on_is_not_requeued(self):
        self.drop()
        self.assertEqual(self.fetch(auto=False), [("w1 left queue #41: required check failed · not set to merge", "wake")])
        self.assertEqual(self.pr_ci_calls(), [])

    def test_a_head_still_running_waits_then_is_requeued_once_green(self):
        self.drop()
        self.pr_ci(verdict=10)
        self.assertEqual(self.fetch(), [("w1 left queue #41: required check failed · waiting for green", "routine")])
        self.assertEqual(self.fetch(), [], "said once")
        self.pr_ci(verdict=0)
        self.assertEqual(self.fetch(), [("w1 left queue #41: requeued 1 of 2", "routine")])
        self.assertEqual(len(self.requeues()), 1)

    def test_a_head_not_green_within_the_hour_wakes_hq(self):
        self.drop()
        self.pr_ci(verdict=10)
        self.fetch()
        with mock.patch.object(follow, "QUEUE_WAIT", 0):
            self.assertEqual(self.fetch(), [("w1 left queue #41: required check failed · not green after an hour", "wake")])
        self.assertEqual(self.requeues(), [])

    def test_requeue_failed_wakes_hq_with_the_reason(self):
        self.drop()
        self.pr_ci(requeue=9, said="REQUEUE-FAILED https://merge-queue.ops.sun.security/pr/sun-security/platform/41: <urlopen error "
                                    "timed out> (the queue page is VPN-only: is Netbird connected?)")
        self.assertEqual(self.fetch(), [("w1 left queue #41: requeue failed · queue page unreachable", "wake")])
        kept = store.read_dict(store.path("run", "requeues.json"))[f"{SLUG}#41"]
        self.assertEqual(kept["requeues"], 0, "a failed requeue is not counted")
        self.assertEqual(self.fetch(), [], "told once")
        self.drop(at="2026-12-01T12:00:00Z")
        self.pr_ci(said="REQUEUE-FAILED no Requeue button on https://merge-queue.ops.sun.security/pr/x: the PR is not blocked in the queue")
        self.assertEqual(self.fetch(at="2026-12-01T12:00:00Z"), [("w1 left queue #41: requeue failed · not blocked", "wake")])

    def test_only_the_configured_repos(self):
        self.assertEqual(config.get("queue_repos"), [SLUG], "sun-security/platform by default")
        self.drop()
        self.assertEqual(self.fetch(slug="o/r"), [])
        self.write_config(queue_repos=["o/r"])
        self.assertEqual(self.fetch(slug="o/r"), [("w1 left queue #41: requeued 1 of 2", "routine")])

    def test_a_retired_workers_open_pr_is_told_by_its_key(self):
        store.append_line(store.path("history.jsonl"), {"ts": __import__("time").time(), "name": "old", "repo": "/x/r",
                                                       "pr": {"url": f"https://github.com/{SLUG}/pull/41", "state": "OPEN"}})
        self.drop("Left the merge queue: conflict")
        with self.gh(), mock.patch.object(prs, "gh", side_effect=self._with_view(prs.gh)):
            found, lines = follow.fetch(caps.CTX, [], {}, follow.known(), lambda t, w="": None)
        self.assertEqual([(line.text, line.kind) for line in lines], [(f"{SLUG}#41 left queue #41: conflict", "wake")])

    def _with_view(self, inner):
        def answer(*args):
            return json.dumps(self.raw()) if args[:2] == ("pr", "view") else inner(*args)
        return answer

    def test_without_the_door_or_a_stub_nothing_runs_and_hq_hears_within_the_hour(self):
        (self.stubs / "python3").unlink()
        self.drop()
        self.assertEqual(self.fetch(), [("w1 left queue #41: required check failed · waiting for green", "routine")])
        self.assertEqual(self.requeues(), [])


class TheDocsSayIt(Case):
    def test_the_skill_and_the_watch_docs_name_the_line_and_the_requeue(self):
        skill = (ROOT / "plugin" / "skills" / "athena" / "SKILL.md").read_text()
        docs = (ROOT / "docs" / "watch.md").read_text()
        for text in (skill, docs):
            for words in ("left queue #<n>: <why>", "--requeue", "queue_repos"):
                self.assertIn(words, text)
        self.assertIn("run/requeues.json", docs)
