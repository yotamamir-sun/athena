"""Expected bot status messages on a worker's PR never wake HQ: the merge-queue bot's status comment and the auto-approver's
approval are logged as suppressed with their reason. Anything not of a known shape still rings as before."""
from harness import Case, ROOT, store

from athena.caps import prs, watch

QUEUE_BODY = "<!-- merge-queue -->\n**Merge queue:** In merge queue group G538... build is running."
AUTO_BODY = "Auto-approved by low-complexity-auto-approve: full-PR risk **29** ≤ **40**, no gate matched."


def _gh(comments=(), reviews=(), latest=(), decision="REVIEW_REQUIRED"):
    """`gh pr view --json` as it answers: a bot's login without `[bot]`, and no __typename."""
    return {"number": 41, "state": "OPEN", "author": {"login": "me"}, "reviewDecision": decision,
            "comments": [{"author": {"login": who}, "body": body} for who, body in comments],
            "reviews": [{"author": {"login": who}, "state": state, "body": body} for who, state, body in reviews],
            "latestReviews": [{"author": {"login": who}, "state": state, "body": body, "authorAssociation": assoc}
                              for who, state, body, assoc in latest]}


def _lines(was, now):
    return [(line.text, line.kind, line.why) for line in watch._pr_lines("w1", prs.reduce(was), prs.reduce(now))]


def _texts(lines, kind=None):
    return [text for text, k, _ in lines if kind is None or k == kind]


class StatusComments(Case):
    def test_the_merge_queue_status_comment_is_quiet_with_its_reason(self):
        was = _gh(comments=[("teammate", "looks fine")])
        now = _gh(comments=[("teammate", "looks fine"), ("sun-merge-queue", QUEUE_BODY)])
        lines = _lines(was, now)
        self.assertNotIn("w1 review comments +1", _texts(lines))
        self.assertEqual(_texts(lines, "wake"), [])
        quiet = [(text, why) for text, kind, why in lines if kind == "quiet"]
        self.assertEqual(len(quiet), 1)
        self.assertEqual(quiet[0][0], "w1 bot status #41")
        self.assertIn("sun-merge-queue", quiet[0][1])
        self.assertIn("merge queue status", quiet[0][1])

    def test_a_bot_suffixed_login_is_the_same_bot(self):
        now = _gh(comments=[("sun-merge-queue[bot]", QUEUE_BODY)])
        lines = _lines(_gh(), now)
        self.assertEqual(_texts(lines, "wake"), [])
        self.assertEqual(_texts(lines, "quiet"), ["w1 bot status #41"], "matched as the known shape, not only as some bot")

    def test_the_suppressed_log_gets_the_line_and_its_reason(self):
        line = next(watch.Line(*row[:2], "w1", "", row[2]) for row in _lines(_gh(), _gh(comments=[("sun-merge-queue", QUEUE_BODY)]))
                    if row[1] == "quiet")
        watch.suppress(watch.safe(line.text), line.why)
        log = store.path("logs", "watch-suppressed.log").read_text()
        self.assertIn("w1 bot status #41 (", log)
        self.assertIn("merge queue status", log)

    def test_a_person_still_rings(self):
        now = _gh(comments=[("teammate", "please rename this")])
        self.assertEqual(_texts(_lines(_gh(), now), "wake"), ["w1 review comments +1"])

    def test_a_person_beside_a_status_comment_still_rings_for_the_person_only(self):
        now = _gh(comments=[("sun-merge-queue", QUEUE_BODY), ("teammate", "please rename this")])
        self.assertEqual(_texts(_lines(_gh(), now), "wake"), ["w1 review comments +1"])

    def test_a_person_quoting_the_marker_still_rings(self):
        now = _gh(comments=[("teammate", QUEUE_BODY)])
        self.assertEqual(_texts(_lines(_gh(), now), "wake"), ["w1 review comments +1"])

    def test_another_bot_with_the_marker_still_rings_as_today(self):
        now = _gh(comments=[("some-other-app", QUEUE_BODY)])
        self.assertEqual(_texts(_lines(_gh(), now), "wake"), ["w1 review comments +1"])

    def test_the_merge_queue_bot_without_its_marker_still_rings(self):
        now = _gh(comments=[("sun-merge-queue", "**Merge queue:** something new happened")])
        self.assertEqual(_texts(_lines(_gh(), now), "wake"), ["w1 review comments +1"])

    def test_the_marker_must_open_the_comment(self):
        now = _gh(comments=[("sun-merge-queue", "Something else first\n<!-- merge-queue -->")])
        self.assertEqual(_texts(_lines(_gh(), now), "wake"), ["w1 review comments +1"])


class AutoApprovals(Case):
    AUTO = ("github-actions", "APPROVED", AUTO_BODY, "NONE")
    PERSON = ("teammate", "APPROVED", "", "MEMBER")

    def test_an_approval_only_from_the_auto_approver_is_quiet_with_its_reason(self):
        now = _gh(latest=[self.AUTO], decision="APPROVED")
        lines = _lines(_gh(), now)
        self.assertNotIn("w1 review APPROVED", _texts(lines, "wake"))
        quiet = [(text, why) for text, kind, why in lines if kind == "quiet"]
        self.assertEqual([text for text, _ in quiet], ["w1 review APPROVED"])
        self.assertIn("github-actions", quiet[0][1])
        self.assertIn("auto-approver", quiet[0][1])

    def test_a_persons_approval_still_rings(self):
        now = _gh(latest=[self.PERSON], decision="APPROVED")
        self.assertEqual(_texts(_lines(_gh(), now), "wake"), ["w1 review APPROVED"])

    def test_a_person_approving_beside_the_auto_approver_still_rings(self):
        now = _gh(latest=[self.AUTO, self.PERSON], decision="APPROVED")
        self.assertEqual(_texts(_lines(_gh(), now), "wake"), ["w1 review APPROVED"])

    def test_a_person_approving_after_the_auto_approver_was_dismissed_still_rings(self):
        was = _gh(latest=[self.AUTO, ("teammate", "COMMENTED", "", "MEMBER")], decision="REVIEW_REQUIRED")
        now = _gh(latest=[self.AUTO, self.PERSON], decision="APPROVED")
        self.assertEqual(_texts(_lines(was, now), "wake"), ["w1 review APPROVED"])

    def test_a_github_actions_approval_of_another_shape_still_rings(self):
        now = _gh(latest=[("github-actions", "APPROVED", "approved by some other workflow", "NONE")], decision="APPROVED")
        self.assertEqual(_texts(_lines(_gh(), now), "wake"), ["w1 review APPROVED"])

    def test_an_approval_no_review_explains_still_rings(self):
        self.assertEqual(_texts(_lines(_gh(), _gh(decision="APPROVED")), "wake"), ["w1 review APPROVED"])

    def test_changes_requested_still_rings(self):
        now = _gh(latest=[("teammate", "CHANGES_REQUESTED", "no", "MEMBER")], decision="CHANGES_REQUESTED")
        self.assertEqual(_texts(_lines(_gh(), now), "wake"), ["w1 review CHANGES_REQUESTED"])


class OnePlace(Case):
    def test_the_known_shapes_live_in_prs_and_docs_name_them(self):
        logins = {login for login, _, _ in prs.STATUS_COMMENTS} | {login for login, _, _ in prs.AUTO_APPROVALS}
        self.assertLessEqual({"sun-merge-queue", "github-actions"}, logins)
        docs = (ROOT / "docs" / "watch.md").read_text()
        for words in ("STATUS_COMMENTS", "AUTO_APPROVALS", "sun-merge-queue", "<!-- merge-queue -->", "low-complexity-auto-approve",
                      "bot status #<n>"):
            self.assertIn(words, docs)
