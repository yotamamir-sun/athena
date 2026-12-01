"""The Tickets board's merge-queue truth (ATHENA-BOARD-QUEUE): In merge queue holds only a PR the queue's own status says it holds
(prs.with_queue), an approved PR outside it sits in Approved · your go or Auto-merge on, a stuck one in Stuck saying why, and every
open PR says whether auto-merge is on. sun-security/platform#12062 (approved, green, auto-merge off, not queued) sat in "Approved /
queued"; #10998 (auto-merge on, checks failing, "Not in the merge queue: not approved") read as "in review, held back". A Discuss
on a card was lost: each dash tab held one of the browser's six connections to the dash with its own live stream, so with six tabs
open the click's POST never left the browser (tests/test_dash_clicks.py). The watch wakes HQ when a PR with auto-merge on sits stuck
outside the queue."""
import json
import re
from unittest import mock

from harness import ROOT, Case, store

from athena.caps import follow, prs, watch
from athena.caps.dash import page, state, tickets, view
from athena.caps.dash.state import PR, Move, Snapshot, Watch

NOW = 1791500000


def open_pr(n=1, **kw) -> PR:
    return PR(**{"number": n, "url": f"https://github.com/acme/web/pull/{n}", "title": f"PLT-1: step {n}", "state": "OPEN",
                 "head": f"sha{n}", **kw})


def board(*prs_):
    s = Snapshot(watch=Watch(ts=NOW, prs={f"acme/web#{p.number}": p for p in prs_}))
    v = view.build(s, NOW, "acme")
    return tickets.build(s, v, NOW, "acme")


def column_of(html: str, stage: str) -> str:
    start = html.find(f'<section class="stage" data-stage="{stage}"')
    return html[start:html.find("</section>", start)] if start >= 0 else ""


def line_of(html: str, n: int) -> str:
    return re.search(rf'<li class="pr-line">(?:(?!<li class="pr-line">).)*?web#{n}</a>.*?</li>', html, re.S)[0]


APPROVED_GO = dict(review="APPROVED", checks="success",
                   move=Move(label="approved · your go to merge", kind="approved", needs=True, athena_merges=True))


class Columns(Case):
    """Which column a PR's ticket sits in: In merge queue on the queue's own word only; approved or auto-merge on is In review,
    saying whose move; dropped is back In review, saying why; a stuck one that was never queued is in Stuck, saying why."""

    def col(self, **kw):
        idx = board(open_pr(**kw))
        return idx.tickets["PLT-1"].stage, idx.tickets["PLT-1"].state

    def test_queued_only_on_the_queues_word(self):
        self.assertEqual(self.col(queued=True, review="APPROVED", auto_merge=True), ("queued", "in merge queue"))
        self.assertEqual(self.col(queued=True), ("queued", "in merge queue"), "GitHub's own queue holds it, approved or not")

    def test_approved_not_queued_is_in_review_saying_whose_move(self):
        """#12062: approved, green, auto-merge off, not queued. The only queue column is In merge queue (a161): In review."""
        self.assertEqual(self.col(**APPROVED_GO), ("review", "in review · approved · your go to merge"))
        self.assertEqual(self.col(review="APPROVED", checks="success"), ("review", "in review · approved, not in the merge queue"),
                         "no move yet")
        self.assertEqual(self.col(checks="success", move=Move(label="your go to merge", kind="mergeable", needs=True))[0], "review",
                         "no review required")

    def test_approved_with_auto_merge_on_is_in_review_until_queued(self):
        self.assertEqual(self.col(**{**APPROVED_GO, "auto_merge": True,
                                     "move": Move(label="approved · auto-merge on", kind="queued", needs=False)}),
                         ("review", "in review · approved · auto-merge on"))

    def test_dropped_is_back_in_review_and_says_why(self):
        """The human (a161): kicked out of the queue, for whatever reason, it is back In review until fixed and queued again."""
        self.assertEqual(self.col(review="APPROVED", auto_merge=True, dropped=True, checks="success"),
                         ("review", "back in review: dropped from the merge queue"))
        self.assertEqual(self.col(review="APPROVED", auto_merge=True, dropped=True, mergeable="CONFLICTING"),
                         ("review", "back in review: dropped from the merge queue · conflicts"))
        self.assertEqual(self.col(review="APPROVED", auto_merge=True, dropped=True, queued=True), ("queued", "in merge queue"),
                         "queued again: the queue's word now wins")

    def test_a_dropped_pr_whose_fix_was_pushed_stays_in_review(self):
        """Dropped, then a fix pushed: the new head has no queue status yet, so nothing says dropped any more, but nothing says
        queued either. The approval is kept and auto-merge is on: In review, never In merge queue, until the queue holds it."""
        dropped = self.col(**{**APPROVED_GO, "auto_merge": True, "dropped": True, "checks": "failure"})
        self.assertEqual(dropped[0], "review")
        fixed = {**APPROVED_GO, "head": "new-head", "auto_merge": True, "checks": "pending",
                 "move": Move(label="approved · auto-merge on", kind="queued", needs=False)}
        self.assertEqual(self.col(**fixed), ("review", "in review · approved · auto-merge on"), "pushed, not requeued yet")
        self.assertEqual(self.col(**{**fixed, "checks": "success"})[0], "review", "green, still not queued")
        self.assertEqual(self.col(**{**fixed, "queued": True})[0], "queued", "only once the queue holds it")

    def test_a_failing_or_conflicting_fix_head_stays_in_review(self):
        """Round 4: dropped, then a fix pushed that fails its checks or conflicts. Not resolved, not back in the queue: In review,
        saying it was dropped and what holds it now, never Stuck."""
        def raw(head, **kw):
            return {"number": 11860, "url": "https://github.com/acme/web/pull/11860", "title": "PLT-1: agents page", "state": "OPEN",
                    "head": head, "review": "APPROVED", "auto_merge": True, "checks": "success", "queued": False, **kw}

        with mock.patch.object(prs, "queue_text", return_value=("Left the merge queue: a required check failed", True)):
            self.assertTrue(prs.with_queue(raw("a" * 40, queue={"state": "PENDING", "at": "t1"}), "acme/web")["dropped"])
        for kw, why in (({"checks": "failure"}, "checks failing"), ({"mergeable": "CONFLICTING"}, "conflicts")):
            p = prs.with_queue(raw("b" * 40, **kw), "acme/web")  # the fix's head: no queue status yet
            idx = board(state.parse_pr(p))
            self.assertEqual((idx.tickets["PLT-1"].stage, idx.tickets["PLT-1"].state),
                             ("review", f"back in review: dropped from the merge queue · {why}"), why)
            self.assertIn(f'<span class="queue-state stuck">dropped from the merge queue · {why}</span>',
                          column_of(page.Page(NOW).tickets_main(idx), "review"))

    def test_platform_11860_dropped_on_a_flaky_check(self):
        """PLT-7802's platform#11860: approved, auto-merge on, dropped by the queue on a flaky check. In review, never In merge
        queue; its card says it was dropped."""
        idx = board(open_pr(11860, review="APPROVED", auto_merge=True, dropped=True, checks="failure",
                            move=Move(label="checks failing", kind="failing", needs=True)))
        html = page.Page(NOW).tickets_main(idx)
        self.assertIn('id="t-plt-1"', column_of(html, "review"))
        self.assertNotIn('id="t-plt-1"', column_of(html, "queued"))
        self.assertIn('<span class="queue-state stuck">dropped from the merge queue · checks failing</span>', column_of(html, "review"))
        self.assertIn("back in review: dropped from the merge queue · checks failing", column_of(html, "review"))

    def test_each_stuck_reason(self):
        """#10998: auto-merge on, checks failing, the queue saying "Not in the merge queue: not approved"."""
        self.assertEqual(self.col(auto_merge=True, checks="failure", review="REVIEW_REQUIRED"), ("stuck", "stuck: checks failing"),
                         "never queued: stuck")
        self.assertEqual(self.col(auto_merge=True, checks="failure", dropped=True, review="REVIEW_REQUIRED"),
                         ("review", "back in review: dropped from the merge queue · checks failing"), "#10998: dropped, so in review")
        self.assertEqual(self.col(**{**APPROVED_GO, "mergeable": "CONFLICTING"}), ("stuck", "stuck: conflicts"))
        self.assertEqual(self.col(auto_merge=True, review="REVIEW_REQUIRED"), ("stuck", "stuck: not approved, no reviewer"))
        self.assertEqual(self.col(review="REVIEW_REQUIRED", requested=["alex"]), ("review", "in review"), "a reviewer is asked")

    def test_a_workers_own_failing_checks_are_not_stuck(self):
        """A live worker (or athena's review) still has it: failing checks are its next step, but a conflict or a drop is stuck."""
        working = Move(label="working", kind="working")
        self.assertEqual(self.col(checks="failure", move=working)[0], "review")
        self.assertEqual(self.col(checks="failure", mergeable="CONFLICTING", move=working), ("stuck", "stuck: conflicts"))

    def test_the_board_has_a_column_each(self):
        idx = board(open_pr(1, **APPROVED_GO), open_pr(2, queued=True), open_pr(3, checks="failure", auto_merge=True))
        self.assertEqual(idx.tickets["PLT-1"].stage, "stuck", "its last PR, #3, is stuck")
        html = page.Page(NOW).tickets_main(idx)
        self.assertEqual(re.findall(r'<h3 id="h-stage-[a-z]+">([^<]+) <span', html),
                         ["Filed", "In progress", "In review", "Stuck", "In merge queue", "Merged"],
                         "the one queue column is In merge queue: no Approved or Auto-merge on column")
        card = column_of(html, "stuck")
        self.assertIn('<span class="queue-state in">in merge queue</span>', card, "#2's line says it is queued")
        self.assertIn('<span class="queue-state stuck">stuck: checks failing</span>', card, "#3's says why it is stuck")
        self.assertIn("stuck: checks failing", card)
        for key in ("review", "queued"):
            self.assertIn('<p class="empty">None.</p>', column_of(html, key))


class LastPR(Case):
    """The human (a161): a card is a ticket, and a ticket may have several PRs; it is placed by its last one, the most recently
    opened, not by any or the best of them."""

    def stage(self, *prs_):
        idx = board(*prs_)
        return idx.tickets["PLT-1"].stage, idx.tickets["PLT-1"].target

    def test_the_most_recently_opened_decides(self):
        self.assertEqual(self.stage(open_pr(1, queued=True, created=NOW - 7200), open_pr(2, requested=["alex"], created=NOW - 60)),
                         ("review", "pr:acme/web#2"), "an older PR in the queue does not carry a newer one in review")
        self.assertEqual(self.stage(open_pr(1, requested=["alex"], created=NOW - 7200), open_pr(2, queued=True, created=NOW - 60)),
                         ("queued", "pr:acme/web#2"))
        self.assertEqual(self.stage(open_pr(1, queued=True, created=NOW - 60), open_pr(2, requested=["alex"], created=NOW - 7200)),
                         ("queued", "pr:acme/web#1"), "opened last, whatever its number")

    def test_a_merged_last_pr_is_merged_and_a_closed_one_is_passed_over(self):
        merged = PR(number=3, url="https://github.com/acme/web/pull/3", title="PLT-1: last", state="MERGED", created=NOW - 60)
        self.assertEqual(self.stage(open_pr(1, requested=["alex"], created=NOW - 7200), merged)[0], "merged")
        closed = PR(number=4, url="https://github.com/acme/web/pull/4", title="PLT-1: given up", state="CLOSED", created=NOW - 30)
        self.assertEqual(self.stage(open_pr(1, queued=True, created=NOW - 7200), closed), ("queued", "pr:acme/web#1"),
                         "a PR closed unmerged was given up or replaced: the last live one decides")

    def test_no_creation_time_falls_back_to_the_number(self):
        self.assertEqual(self.stage(open_pr(1, queued=True), open_pr(2, dropped=True, review="APPROVED"))[0], "review")


class Badge(Case):
    """Every open or draft PR on a card says whether GitHub will merge it by itself (autoMergeRequest)."""

    def test_on_and_off(self):
        idx = board(open_pr(1, **{**APPROVED_GO, "auto_merge": True}), open_pr(2, draft=True),
                    PR(number=3, url="https://github.com/acme/web/pull/3", title="PLT-1: done", state="MERGED"))
        html = page.Page(NOW).tickets_main(idx)
        line = lambda n: re.search(rf'<li class="pr-line">(?:(?!<li class="pr-line">).)*?web#{n}</a>.*?</li>', html, re.S)[0]  # noqa: E731
        self.assertIn('<span class="automerge on">auto-merge on</span>', line(1))
        self.assertIn('<span class="automerge off">auto-merge off</span>', line(2), "a draft too")
        self.assertNotIn("auto-merge", line(3), "a merged PR has nothing left to merge")
        idx = board(open_pr(4, requested=["alex"], created=NOW),
                    PR(number=5, url="https://github.com/acme/web/pull/5", title="PLT-1: old", state="MERGED", dropped=True))
        self.assertNotIn("dropped", line_of(page.Page(NOW).tickets_main(idx), 5), "'dropped' only on an open PR's line")

    def test_read_from_watch_json(self):
        d = self.tmp / "s"
        d.mkdir()
        (d / "watch.json").write_text(json.dumps({"ts": NOW, "prs": {"acme/web#1": {
            "number": 1, "url": "https://github.com/acme/web/pull/1", "state": "OPEN", "auto_merge": True, "dropped": True,
            "mergeable": "CONFLICTING", "queued": False}}}))
        p = state.Store(d).load().watch.prs["acme/web#1"]
        self.assertEqual((p.auto_merge, p.dropped, p.mergeable, p.queued), (True, True, "CONFLICTING", False))


class QueueWord(Case):
    """prs.with_queue reads the queue's own status text once: queued on "Position n of m", dropped on "Left" or "Not in"."""

    def reduced(self, state="PENDING"):
        return {"head": "a" * 40, "queued": False, "queue": {"state": state, "at": "2026-12-01T09:00:00Z"}}

    def word(self, text, state="PENDING"):
        with mock.patch.object(prs, "queue_text", return_value=(text, True)) as read:
            p = prs.with_queue(self.reduced(state), "sun-security/platform")
        return p.get("queued"), p.get("dropped"), read.call_count

    def test_each_word(self):
        self.assertEqual(self.word("Position 2 of 3 in the merge queue"), (True, False, 1))
        self.assertEqual(self.word("Not in the merge queue: not approved"), (False, True, 1), "#10998")
        self.assertEqual(self.word("Left the merge queue: a required check failed"), (False, True, 1))
        self.assertEqual(self.word("Waiting for checks"), (False, False, 1))
        self.assertEqual(self.word("", state="FAILURE"), (False, True, 0), "a failed queue status: kicked out, with no call")
        self.assertEqual(self.word("", state="SUCCESS"), (False, None, 0))
        self.assertEqual(prs.reduce_checks([{"name": "ci", "conclusion": "STARTUP_FAILURE"}]), "failure", "checks keep every failure")

    def test_a_drop_holds_for_the_pr_until_it_is_queued_again(self):
        """A drop is read per head, but holds per PR (round 4): a fix pushed to a new head has no queue status yet, and stays dropped
        until the queue holds the PR again, or it is merged or closed."""
        def read(head, text=None, **kw):
            p = {"number": 11860, "state": "OPEN", "head": head, "queued": False, **kw}
            if text is not None:
                p["queue"] = {"state": "PENDING", "at": head}
            with mock.patch.object(prs, "queue_text", return_value=(text or "", True)):
                p = prs.with_queue(p, "sun-security/platform")
            return bool(p.get("queued")), bool(p.get("dropped"))

        self.assertEqual(read("a", "Left the merge queue: a required check failed"), (False, True))
        self.assertEqual(read("b"), (False, True), "the fix's new head, no queue status yet")
        self.assertEqual(read("b", "Waiting for checks"), (False, True), "a status that says nothing of the queue")
        self.assertEqual(read("c", "Position 1 of 2 in the merge queue"), (True, False), "queued again")
        self.assertEqual(read("d"), (False, False), "and the drop is forgotten")
        self.assertEqual(read("e", "Not in the merge queue: conflicts"), (False, True))
        self.assertEqual(read("e", state="MERGED"), (False, False), "merged: nothing to hold")
        self.assertEqual(read("f"), (False, False))
        self.assertEqual(store.read_dict(store.path("run", "queue-dropped.json")), {})


class StuckWake(Case):
    """A followed PR with auto-merge on, outside the merge queue and stuck for 15 minutes, wakes HQ once per head and reason."""

    def pr(self, **kw):
        return {"state": "OPEN", "draft": False, "queued": False, "auto_merge": True, "head": "a" * 40, "review": "APPROVED",
                "checks": "success", "mergeable": "MERGEABLE", "requested": [], **kw}

    def test_reasons(self):
        self.assertEqual(follow.stuck_reason(self.pr(checks="failure", review="REVIEW_REQUIRED", dropped=True)), "checks failing")
        self.assertEqual(follow.stuck_reason(self.pr(mergeable="CONFLICTING")), "conflicts")
        self.assertEqual(follow.stuck_reason(self.pr(dropped=True)), "dropped from the queue")
        self.assertEqual(follow.stuck_reason(self.pr(review="REVIEW_REQUIRED")), "not approved, no reviewer")
        for quiet in (self.pr(), self.pr(review="REVIEW_REQUIRED", requested=["alex"]), self.pr(review=""),
                      self.pr(review="CHANGES_REQUESTED"), self.pr(review="REVIEW_REQUIRED", move={"kind": "awaiting"}),
                      self.pr(checks="failure", auto_merge=False),
                      self.pr(checks="failure", queued=True), self.pr(checks="failure", draft=True), self.pr(checks="failure", state="MERGED")):
            self.assertEqual(follow.stuck_reason(quiet), "", quiet)

    def test_once_per_head_and_reason_after_fifteen_minutes(self):
        key = "sun-security/platform#10998"
        last, told = {}, []

        def tick(p, at, worker="plt-1"):
            nonlocal last
            last, lines = follow.stuck_prs([(key, p, worker, worker)], last, NOW + at)
            told.extend((line.text, line.kind) for line in lines)
            return [line.text for line in lines]

        failing = self.pr(checks="failure")
        self.assertEqual(tick(failing, 0), [], "just seen")
        self.assertEqual(tick(failing, follow.STUCK_AFTER - 1), [])
        self.assertEqual(tick(failing, follow.STUCK_AFTER), ["plt-1 stuck #10998: checks failing"])
        self.assertEqual(tick(failing, follow.STUCK_AFTER + 600), [], "once")
        self.assertEqual(tick(self.pr(mergeable="CONFLICTING"), follow.STUCK_AFTER + 700), ["plt-1 stuck #10998: conflicts"],
                         "a new reason on the same head")
        self.assertEqual(tick(self.pr(checks="failure", head="b" * 40), follow.STUCK_AFTER + 800), [], "a new head starts again")
        self.assertEqual(tick(self.pr(checks="failure", head="b" * 40), 2 * follow.STUCK_AFTER + 800, worker=None),
                         [f"{key} stuck #10998: checks failing"], "no live worker: the PR's own name")
        self.assertEqual(tick(self.pr(head="b" * 40), 3 * follow.STUCK_AFTER), [], "no longer stuck")
        self.assertEqual(tick(self.pr(checks="failure", head="b" * 40), 5 * follow.STUCK_AFTER, worker=None), [],
                         "a rerun failing again on the same head is not news")
        self.assertEqual(store.read_dict(store.path("run", "stuck.json"))[key]["told"], ["checks failing"], "kept on disk")
        last, _ = follow.stuck_prs([], last, NOW + 6 * follow.STUCK_AFTER)
        self.assertEqual(last, {}, "a PR no longer followed open is forgotten")
        self.assertTrue(all(kind == "wake" for _, kind in told))
        for text, _ in told:
            self.assertEqual(watch.allow_line(text), text, "a wake HQ may read")
        self.assertIsNone(watch.allow_line("plt-1 stuck #10998: Not in the merge queue: rm -rf"), "never GitHub's own words")

    def test_the_skill_says_what_to_do(self):
        skill = (ROOT / "plugin/skills/athena/SKILL.md").read_text()
        self.assertIn("| `<w> stuck #<n>: <why>`, or `<owner/repo>#<n> stuck #<n>: <why>`", skill)
        for why in ("checks failing", "conflicts", "dropped from the queue", "not approved, no reviewer"):
            self.assertIn(f"`{why}`", skill)
