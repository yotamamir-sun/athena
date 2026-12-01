"""ATHENA-PR-BUTTONS: every row whose ask is a PR action carries that PR's buttons. a156 ("Session protections", a request filed with
--pr sun-security/platform#11982 and --need "Click Review + post and Auto-merge on #11982") showed only Done and Reply: its PR was
approved by a teammate, not posted in #open-prs, auto-merge off, checks pending, so its move read "checks running" (not the human's)
and its worker's row sat In flight, and an item carried buttons only from a PR whose move was the human's."""
from harness import Case

from athena.caps import items
from athena.kernel import store
from athena.cli import UserError
from athena.caps.dash import state
from athena.caps.dash.state import Action, Ask, Hook, Move, PR, Snapshot, Watch, WatchWorker, Worker
from athena.caps.dash.view import build

from test_dash_view import FIXTURE_NOW, DashCase, between, find, render, write
from test_dash_view import queued as items_queued

KEY = "acme/web#20"
URL = "https://github.com/acme/web/pull/20"


def a156_pr(**over) -> PR:
    """a156's PR: a teammate approved it, it is not posted in #open-prs, auto-merge is off and its checks are running."""
    p = PR(number=20, url=URL, state="OPEN", title="session protections", head="e9114430d467", branch="b20", base="main",
           review="APPROVED", reviews={"oprtz": "APPROVED"}, checks="pending",
           move=Move(label="checks running", kind="pending", needs=False, athena_merges=True))
    for k, v in over.items():
        setattr(p, k, v)
    return p


def ask(kind="request", next_="you", need="Click Review + post and Auto-merge on #20") -> Ask:
    return Ask(id="a1", kind=kind, next=next_, name="Session protections", text="Session protections: send #20", pr=KEY, need=need,
               created=FIXTURE_NOW - 60)


def followed_snapshot(a, p, posted=None, channel="C0REVIEWS01") -> Snapshot:
    s = Snapshot(asks=[a], hooks={}, watch=Watch(ts=FIXTURE_NOW, prs={KEY: p}))
    s.open_prs_channel, s.posted = channel, dict(posted or {})
    return s


def worker_snapshot(a, p, report="DONE") -> Snapshot:
    """a156's PR as live worker w1's, which reported DONE and passed HQ's review (its move not gated)."""
    a.workers = ["w1"]
    s = Snapshot(asks=[a], workers=[Worker(name="w1", state="live", updated=FIXTURE_NOW - 30)],
                 hooks={"w1": Hook(state="idle", report=state.Report(status=report))},
                 watch=Watch(ts=FIXTURE_NOW, workers={"w1": WatchWorker(pr=p)}))
    s.open_prs_channel, s.posted = "C0REVIEWS01", {}
    return s


class A156(DashCase):
    def test_the_a156_row_and_full_view_offer_review_post_and_auto_merge(self):
        for name, s in (("followed", followed_snapshot(ask(), a156_pr())), ("live worker's", worker_snapshot(ask(), a156_pr()))):
            with self.subTest(name):
                v = build(s, FIXTURE_NOW, "acme")
                it = find(v.needs_you, "a1")
                self.assertEqual(self.row_pills(v, "ask-a1"), "review-post auto-merge done reply")
                self.assertEqual(it.need, "Click Review + post and Auto-merge on #20", "its own need stays")
                carried = v.actionable["pr:" + KEY]
                self.assertTrue(carried.allows("review-post") and carried.allows("auto-merge") and carried.head == "e9114430d467", carried)
                self.assertFalse(carried.allows("go"), "checks running: no Merge, the merge rules are as they were")
                row = between(render(v), '<li id="ask-a1"', "</li>")
                self.assertIn('data-option="auto-merge" data-head="e9114430d467"', row)

    def test_athenas_gate_holds_them_on_a_live_workers_pr_whatever_its_checks_read(self):
        """The real a156's worker had last reported IN_PROGRESS: athena's gate still held its PR, its checks running or green, so
        an item on it carries no send buttons either way, and a need asking for them is refused (NeedNamesAButton)."""
        for checks, kind, label in (("pending", "pending", "checks running"), ("success", "working", "working")):
            with self.subTest(checks):
                p = a156_pr(checks=checks, move=Move(label=label, kind=kind, athena_merges=True, gated=True))
                v = build(worker_snapshot(ask(), p, report="IN_PROGRESS"), FIXTURE_NOW, "acme")
                self.assertEqual(self.row_pills(v, "ask-a1"), "done reply")
                self.assertNotIn("pr:" + KEY, v.actionable)

    def test_the_full_view_shows_them_under_the_need(self):
        d = self.dir()
        write(d / state.ASKS, '{"next": 2, "items": [{"id": "a1", "kind": "request", "text": "Session protections: send #20", '
                              '"name": "Session protections", "next": "you", "pr": "acme/web#20", '
                              '"need": "Click Review + post and Auto-merge on #20", '
                              f'"created": {FIXTURE_NOW - 600}, "updated": {FIXTURE_NOW - 600}, "log": []}}]}}')
        write(d / state.WATCH, f'{{"ts": {FIXTURE_NOW}, "workers": {{}}, "prs": {{"acme/web#20": {{"number": 20, "url": "{URL}", '
                               '"state": "OPEN", "title": "session protections", "head": "e9114430d467", "checks": "pending", '
                               '"review": "APPROVED", "reviews": {"oprtz": "APPROVED"}, "auto_merge": false, '
                               '"move": {"kind": "pending", "label": "checks running", "needs": false, "human_merge": false}}}}')
        self.open_prs_on(d, "{}\n")
        srv, base = self.start(d)
        code, body = self.get(base + "/item/a1")
        self.assertEqual(code, 200)
        need = between(body, '<section class="need">', "</section>")
        self.assertIn("Click Review &#43; post and Auto-merge on #20", need)
        self.assertIn('data-item="pr:acme/web#20"', need)
        self.assertIn('data-option="review-post"', need)
        self.assertIn('data-option="auto-merge" data-head="e9114430d467"', need)
        code, out = self.post(srv, base, '{"item": "pr:acme/web#20", "option": "auto-merge", "head": "e9114430d467"}')
        self.assertEqual(code, 202, out)
        code, out = self.post(srv, base, '{"item": "pr:acme/web#20", "option": "review-post"}')
        self.assertEqual(code, 202, out)


    def test_a_carried_send_button_is_taken_when_its_pr_has_a_row_of_its_own(self):
        """Approved and green, not posted: the PR's own Needs you row offers Merge and Auto-merge, the item on it Review + post too,
        and a click on that is taken, though the PR's own row does not show it."""
        d = self.dir()
        write(d / state.ASKS, '{"next": 2, "items": [{"id": "a1", "kind": "request", "text": "Session protections: send #20", '
                              '"name": "Session protections", "next": "you", "pr": "acme/web#20", '
                              '"need": "Click Review + post and Auto-merge on #20", '
                              f'"created": {FIXTURE_NOW - 600}, "updated": {FIXTURE_NOW - 600}, "log": []}}]}}')
        write(d / state.WATCH, f'{{"ts": {FIXTURE_NOW}, "workers": {{}}, "prs": {{"acme/web#20": {{"number": 20, "url": "{URL}", '
                               '"state": "OPEN", "title": "session protections", "head": "e9114430d467", "checks": "success", '
                               '"review": "APPROVED", "reviews": {"oprtz": "APPROVED"}, "auto_merge": false, '
                               '"move": {"kind": "approved", "label": "approved · your go to merge", "needs": true, '
                               '"human_merge": false}}}}')
        self.open_prs_on(d, "{}\n")
        srv, base = self.start(d)
        _, v, _ = srv.snapshot()
        self.assertEqual(self.row_pills(v, "pr-acme-web-20"), "open-pr go auto-merge discuss reply", "the PR's own row is as it was")
        self.assertEqual(self.row_pills(v, "ask-a1"), "review-post open-pr go auto-merge done reply")
        code, out = self.post(srv, base, '{"item": "pr:acme/web#20", "option": "review-post"}')
        self.assertEqual(code, 202, out)
        got = items_queued(d)
        self.assertTrue(len(got) == 1 and got[0].item == "pr:acme/web#20" and got[0].option == "review-post", got)


class EveryKind(DashCase):
    def test_decision_result_and_promise_items_carry_them_too(self):
        for kind, own in (("decision", "snooze reply"), ("result", "done snooze reply"), ("promise", "done reply")):
            with self.subTest(kind):
                v = build(followed_snapshot(ask(kind), a156_pr()), FIXTURE_NOW, "acme")
                group = v.ready if kind == "result" else v.needs_you
                self.assertEqual(find(group, "a1").id, "ask-a1", f"{kind} in its group")
                self.assertEqual(self.row_pills(v, "ask-a1"), "review-post auto-merge " + own)

    def test_a_result_for_athena_still_carries_them(self):
        v = build(followed_snapshot(ask("result", "athena"), a156_pr()), FIXTURE_NOW, "acme")
        self.assertEqual(self.row_pills(v, "ask-a1"), "review-post auto-merge done snooze reply")


class WhichButtons(DashCase):
    def test_posted_with_no_reviewer_offers_request_reviewers(self):
        p = a156_pr(review="REVIEW_REQUIRED", reviews={}, move=Move(label="not sent for review", kind="unrequested", needs=True,
                                                                   athena_merges=True))
        v = build(followed_snapshot(ask(need="Click Request reviewers on #20"), p, posted={KEY: FIXTURE_NOW - 600}), FIXTURE_NOW, "acme")
        self.assertEqual(self.row_pills(v, "ask-a1"), "request-review auto-merge done reply")
        # The same while its checks run and it is in flight: posted, nobody asked.
        p = a156_pr(review="REVIEW_REQUIRED", reviews={})
        v = build(followed_snapshot(ask(need="Click Request reviewers on #20"), p, posted={KEY: FIXTURE_NOW - 600}), FIXTURE_NOW, "acme")
        self.assertEqual(self.row_pills(v, "ask-a1"), "request-review auto-merge done reply")
        # One that needs no review is never offered it.
        p = a156_pr(review="", reviews={})
        v = build(followed_snapshot(ask(need="x"), p, posted={KEY: FIXTURE_NOW - 600}), FIXTURE_NOW, "acme")
        self.assertEqual(self.row_pills(v, "ask-a1"), "auto-merge done reply")

    def test_athenas_gate_holds_them_while_its_worker_works_or_hq_reviews(self):
        for kind in ("working", "reviewing"):
            with self.subTest(kind):
                p = a156_pr(checks="success", move=Move(label=kind, kind=kind, athena_merges=True))
                self.assertEqual(self.row_pills(build(followed_snapshot(ask(), p), FIXTURE_NOW, "acme"), "ask-a1"), "done reply")

    def test_reviewed_but_not_posted_offers_review_post(self):
        v = build(followed_snapshot(ask(), a156_pr(auto_merge=True, move=Move(label="approved · auto-merge on", kind="queued",
                                                                              athena_merges=True))), FIXTURE_NOW, "acme")
        self.assertEqual(self.row_pills(v, "ask-a1"), "done reply", "approved and auto-merge on: nothing left to send or merge")
        v = build(followed_snapshot(ask(), a156_pr(checks="success", move=Move(label="approved · your go to merge", kind="approved",
                                                                               needs=True, athena_merges=True))), FIXTURE_NOW, "acme")
        self.assertEqual(self.row_pills(v, "ask-a1"), "review-post open-pr go auto-merge done reply", "approved and green, not posted")

    def test_approved_with_auto_merge_on_hides_auto_merge(self):
        p = a156_pr(auto_merge=True, review="REVIEW_REQUIRED", reviews={},
                    move=Move(label="not sent for review", kind="unrequested", needs=True, athena_merges=True))
        v = build(followed_snapshot(ask(), p), FIXTURE_NOW, "acme")
        self.assertEqual(self.row_pills(v, "ask-a1"), "review-post done reply")
        p = a156_pr(auto_merge=True, checks="success", move=Move(label="approved · auto-merge on", kind="queued", athena_merges=True))
        v = build(followed_snapshot(ask(), p, posted={KEY: FIXTURE_NOW - 600}), FIXTURE_NOW, "acme")
        self.assertNotIn("auto-merge", self.row_pills(v, "ask-a1"))
        self.assertFalse(v.actionable.get("pr:" + KEY) and v.actionable["pr:" + KEY].allows("auto-merge"))

    def test_a_human_merge_repo_offers_no_auto_merge_or_merge(self):
        for kind, label, checks, needs in (("pending", "checks running", "pending", False),
                                           ("approved", "approved · yours to merge", "success", True)):
            with self.subTest(kind):
                p = a156_pr(checks=checks, move=Move(label=label, kind=kind, needs=needs, athena_merges=False))
                v = build(followed_snapshot(ask(), p), FIXTURE_NOW, "acme")
                pills = self.row_pills(v, "ask-a1")
                self.assertTrue(pills.startswith("review-post"), pills)
                self.assertNotIn("auto-merge", pills)
                self.assertNotIn(" go ", f" {pills} ")

    def test_a_queued_click_holds_its_button_on_the_item(self):
        s = followed_snapshot(ask(), a156_pr())
        s.actions = [Action(seq=1, ts=FIXTURE_NOW - 30, item="pr:" + KEY, option="auto-merge", status="queued")]
        v = build(s, FIXTURE_NOW, "acme")
        self.assertEqual(self.row_pills(v, "ask-a1"), "review-post done reply")
        self.assertEqual(find(v.needs_you, "a1").sent, "auto-merge sent")

    def test_failing_changes_draft_and_closed_carry_no_send_buttons(self):
        for kind, over in (("failing", {"checks": "failure"}), ("changes", {"review": "CHANGES_REQUESTED"}), ("draft", {"draft": True}),
                           ("merged", {"state": "MERGED"})):
            with self.subTest(kind):
                p = a156_pr(move=Move(label=kind, kind=kind, needs=kind == "failing", athena_merges=True), **over)
                pills = self.row_pills(build(followed_snapshot(ask(), p), FIXTURE_NOW, "acme"), "ask-a1")
                self.assertNotIn("review-post", pills)
                self.assertNotIn("auto-merge", pills)


class NeedNamesAButton(Case):
    """`athena item add/edit` refuses a --need that names a PR button its row would not offer."""

    def watch(self, p: str, posted="{}"):
        (store.state_dir() / "watch.json").write_text(
            f'{{"ts": 1, "workers": {{}}, "prs": {{"acme/web#20": {{"number": 20, "url": "{URL}", "state": "OPEN", "head": "e9114430d467", '
            f'"title": "t", {p}}}}}}}')
        (store.state_dir() / "config.json").write_text('{"version": 1, "open_prs_channel": "C0REVIEWS01"}')
        (store.state_dir() / "open-prs-posted.json").write_text(posted)

    PENDING = ('"checks": "pending", "review": "APPROVED", "auto_merge": false, '
               '"move": {"kind": "pending", "label": "checks running", "needs": false, "human_merge": false}')
    HUMAN = ('"checks": "success", "review": "APPROVED", "auto_merge": false, '
             '"move": {"kind": "approved", "label": "approved · yours to merge", "needs": true, "human_merge": true}')

    def test_the_a156_need_is_taken_when_its_row_offers_both(self):
        self.watch(self.PENDING)
        item = items.add("Session protections", next_="you", pr=KEY, need="Click Review + post and Auto-merge on #20")
        self.assertEqual(item["need"], "Click Review + post and Auto-merge on #20")

    def test_a_button_the_row_lacks_is_refused_saying_why(self):
        self.watch(self.HUMAN)
        with self.assertRaises(UserError) as caught:
            items.add("Ship it", next_="you", pr=KEY, need="Approved: click Auto-merge on #20")
        msg = str(caught.exception)
        self.assertIn("Auto-merge", msg)
        self.assertIn("acme/web#20", msg)
        self.assertIn("human merges", msg)
        self.assertFalse(items.load()["items"], "nothing filed")
        with self.assertRaises(UserError) as caught:
            items.add("Ship it", next_="you", pr=KEY, need="Click Merge on #20")
        self.assertIn("Merge", str(caught.exception))
        self.watch(self.PENDING, posted='{"acme/web#20": "1"}')
        with self.assertRaises(UserError) as caught:
            items.add("Send it", next_="you", pr=KEY, need="Click Review + post on #20")
        self.assertIn("posted", str(caught.exception))
        with self.assertRaises(UserError) as caught:
            items.add("Merge it", next_="you", pr=KEY, need="Click Merge on #20")
        self.assertIn("checks", str(caught.exception))

    def test_a_pr_athenas_gate_holds_is_refused_saying_so(self):
        self.watch(self.PENDING.replace('"human_merge": false', '"human_merge": false, "gated": true'))
        with self.assertRaises(UserError) as caught:
            items.add("Session protections", next_="you", pr=KEY, need="Click Review + post and Auto-merge on #20")
        self.assertIn("athena's gate holds it", str(caught.exception))

    def test_a_pr_athena_does_not_follow_is_refused(self):
        with self.assertRaises(UserError) as caught:
            items.add("Ship it", next_="you", pr="acme/web#99", need="Click Auto-merge on #99")
        self.assertIn("does not follow", str(caught.exception))

    def test_a_need_naming_no_button_or_an_item_with_no_pr_is_taken(self):
        self.watch(self.HUMAN)
        items.add("Ship it", next_="you", pr=KEY, need="Merge it on GitHub once Itay agrees")
        items.add("Ship it", next_="you", pr=KEY, need="Approved: Merge it on GitHub")
        items.add("Ship it", next_="you", need="Click Auto-merge on the PR Itay sends")

    def test_edit_is_checked_too_and_a_refused_edit_saves_nothing(self):
        self.watch(self.HUMAN)
        item = items.add("Ship it", next_="you", pr=KEY, need="Approved and green: open the PR")
        with self.assertRaises(UserError) as caught:
            items.edit(item["id"], need="Click Auto-merge on #20")
        self.assertIn("Auto-merge", str(caught.exception))
        self.assertEqual(items.load()["items"][0]["need"], "Approved and green: open the PR")
        self.watch(self.PENDING)
        items.edit(item["id"], need="Click Auto-merge on #20")
        self.assertEqual(items.load()["items"][0]["need"], "Click Auto-merge on #20")
        # A snoozed item is checked as the edit saves it: awake.
        data = items.load()
        data["items"][0]["snooze"] = 4102444800
        items.save(data)
        self.watch(self.HUMAN)
        with self.assertRaises(UserError):
            items.edit(item["id"], need="Click Auto-merge on #20 now")
        self.watch(self.PENDING)
        # A --pr moved to a PR whose row lacks it is refused as well.
        with self.assertRaises(UserError):
            items.edit(item["id"], pr="acme/web#99")


if __name__ == "__main__":
    import unittest
    unittest.main()


class MoveSaysGated(Case):
    """prs.move says whether athena's gate holds a live worker's PR, whatever its checks read: an approved PR whose checks run reads
    "pending" before the gate is asked, so the dash cannot tell from its kind."""

    def test_gated_until_done_and_reviewed_at_its_head(self):
        from athena.caps import prs
        p = {"state": "OPEN", "review": "APPROVED", "checks": "pending", "head": "a" * 40}
        self.assertEqual(prs.move(p, True, False, None, False)["kind"], "pending")
        self.assertTrue(prs.move(p, True, False, None, False)["gated"], "not reported")
        self.assertTrue(prs.move(p, True, False, {"verdict": "pass", "head": "b" * 40}, True)["gated"], "reviewed at another head")
        self.assertFalse(prs.move(p, True, False, {"verdict": "pass", "head": "a" * 40}, True)["gated"], "DONE and reviewed here")
        self.assertFalse(prs.move(p, False, False)["gated"], "no live worker")
        self.assertTrue(prs.move({**p, "checks": "success"}, True, False, None, False)["gated"])
