"""The Tickets board's merge-queue truth (ATHENA-BOARD-QUEUE): In merge queue holds only a PR the queue's own status says it holds
(prs.with_queue), an approved PR outside it sits in Approved · your go or Auto-merge on, a stuck one in Stuck saying why, and every
open PR says whether auto-merge is on. sun-security/platform#12062 (approved, green, auto-merge off, not queued) sat in "Approved /
queued"; #10998 (auto-merge on, checks failing, "Not in the merge queue: not approved") read as "in review, held back". A Discuss
on a card was lost: each dash tab held one of the browser's six connections to the dash with its own live stream, so with six tabs
open the click's POST never left the browser. The watch wakes HQ when a PR with auto-merge on sits stuck outside the queue."""
import json
import re
import shutil
import threading
import urllib.request
from unittest import mock

from harness import ROOT, Case, store

from athena.caps import follow, items, prs, watch
from athena.caps.dash import page, server, state, tickets, view
from athena.caps.dash.state import PR, Move, Snapshot, Watch

NOW = 1791500000
FIXTURE = ROOT / "tests" / "fixtures" / "dash" / "tickets"
APP_JS = (ROOT / "athena/caps/dash/static/app.js").read_text()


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


APPROVED_GO = dict(review="APPROVED", checks="success",
                   move=Move(label="approved · your go to merge", kind="approved", needs=True, athena_merges=True))


class Columns(Case):
    """Which column a PR's ticket sits in: the queue's own word for queued, whose move for approved, and why for stuck."""

    def col(self, **kw):
        idx = board(open_pr(**kw))
        return idx.tickets["PLT-1"].stage, idx.tickets["PLT-1"].state

    def test_queued_only_on_the_queues_word(self):
        self.assertEqual(self.col(queued=True, review="APPROVED", auto_merge=True), ("queued", "in merge queue"))
        self.assertEqual(self.col(queued=True), ("queued", "in merge queue"), "GitHub's own queue holds it, approved or not")

    def test_approved_not_queued_is_the_humans_go(self):
        """#12062: approved, green, auto-merge off, not queued. Never In merge queue: Approved · your go, saying whose move."""
        self.assertEqual(self.col(**APPROVED_GO), ("approved", "approved · your go to merge"))
        self.assertEqual(self.col(review="APPROVED", checks="success"), ("approved", "approved · your go to merge"), "no move yet")
        self.assertEqual(self.col(checks="success", move=Move(label="your go to merge", kind="mergeable", needs=True)),
                         ("approved", "your go to merge"), "no review required")

    def test_approved_with_auto_merge_on_waits_outside_the_queue(self):
        self.assertEqual(self.col(**{**APPROVED_GO, "auto_merge": True,
                                     "move": Move(label="approved · auto-merge on", kind="queued", needs=False)}),
                         ("automerge", "approved · auto-merge on, not queued yet"))

    def test_dropped_is_stuck_and_says_so(self):
        self.assertEqual(self.col(review="APPROVED", auto_merge=True, dropped=True, checks="success"),
                         ("stuck", "stuck: dropped from the queue"))

    def test_each_stuck_reason(self):
        """#10998: auto-merge on, checks failing, the queue saying "Not in the merge queue: not approved"."""
        self.assertEqual(self.col(auto_merge=True, checks="failure", dropped=True, review="REVIEW_REQUIRED"),
                         ("stuck", "stuck: checks failing"))
        self.assertEqual(self.col(**{**APPROVED_GO, "mergeable": "CONFLICTING"}), ("stuck", "stuck: conflicts"))
        self.assertEqual(self.col(auto_merge=True, review="REVIEW_REQUIRED"), ("stuck", "stuck: not approved, no reviewer"))
        self.assertEqual(self.col(review="REVIEW_REQUIRED", requested=["alex"]), ("review", "in review"), "a reviewer is asked")

    def test_a_workers_own_failing_checks_are_not_stuck(self):
        """A live worker (or athena's review) still has it: failing checks are its next step, but a conflict or a drop is stuck."""
        working = Move(label="working", kind="working")
        self.assertEqual(self.col(checks="failure", move=working)[0], "review")
        self.assertEqual(self.col(checks="failure", mergeable="CONFLICTING", move=working), ("stuck", "stuck: conflicts"))

    def test_the_board_has_a_column_each_and_the_stuck_one_beats_the_rest(self):
        idx = board(open_pr(1, **APPROVED_GO), open_pr(2, queued=True), open_pr(3, checks="failure", auto_merge=True))
        self.assertEqual(idx.tickets["PLT-1"].stage, "stuck", "one stuck PR makes its ticket stuck, whatever its others do")
        html = page.Page(NOW).tickets_main(idx)
        self.assertEqual(re.findall(r'<h3 id="h-stage-[a-z]+">([^<]+) <span', html),
                         ["Filed", "In progress", "In review", "Stuck", "Approved · your go", "Auto-merge on", "In merge queue", "Merged"])
        card = column_of(html, "stuck")
        self.assertIn('<span class="queue-state in">in merge queue</span>', card, "#2's line says it is queued")
        self.assertIn('<span class="queue-state stuck">stuck: checks failing</span>', card, "#3's says why it is stuck")
        self.assertIn("stuck: checks failing", card)
        for key in ("approved", "automerge", "queued"):
            self.assertIn('<p class="empty">None.</p>', column_of(html, key))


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
        self.assertEqual(self.word("", state="FAILURE"), (False, True, 0), "a failed queue status is a drop, with no call")
        self.assertEqual(self.word("", state="SUCCESS"), (False, None, 0))


class Discuss(Case):
    """A Discuss (or Reply) on a Tickets card reaches `athena ask queue` and rings HQ, with any number of dash tabs open."""

    def setUp(self):
        super().setUp()
        shutil.copytree(FIXTURE, self.state, dirs_exist_ok=True)
        self.dash = server.Server(self.state, 0, "acme", athena=False)
        self.dash.now = lambda: NOW
        httpd = server.DashHTTPServer(("127.0.0.1", 0), server.make_handler(self.dash))
        httpd.daemon_threads = True
        self.dash.port = httpd.server_address[1]
        self.dash.refresh(True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        self.base = f"http://127.0.0.1:{self.dash.port}"

    def post(self, body, token=None):
        req = urllib.request.Request(self.base + "/api/action", method="POST", data=json.dumps(body).encode(), headers={
            "Content-Type": "application/json", "X-Athena-Token": token or self.dash.token, "Origin": self.base})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def test_a_cards_discuss_is_queued_and_rings_hq(self):
        _, html = self.dash.ticket_index()
        target = re.search(r'<li id="t-abc-202".*?<div class="acts ticket-acts" data-item="([^"]+)"', html, re.S)[1]
        self.assertEqual(self.post({"item": target, "discuss": True})[0], 202)
        self.assertEqual(self.post({"item": target, "text": "hold it until Friday"})[0], 202)
        entries = items.queue(now=NOW + 60)
        self.assertEqual([(e["item"], e.get("discuss"), e.get("reply")) for e in entries],
                         [(target, True, None), (target, None, "hold it until Friday")])
        lines = [line.text for line in items.tick(None, NOW + 60) if line.kind == "wake"]
        self.assertEqual(lines, [f"dash-queue {entries[-1]['seq']}"], "HQ is rung for it")
        self.assertTrue(watch.RING.match(lines[0]))

    def test_a_stale_token_is_refused_by_name_and_the_page_has_the_new_one(self):
        """A dash restarted since the page loaded refuses its token with "reload the page"; the page reads the new one from "/"."""
        code, out = self.post({"item": "t3", "discuss": True}, token="0" * 32)
        self.assertEqual((code, out.get("error")), (403, "reload the page"))
        with urllib.request.urlopen(self.base + "/", timeout=5) as r:
            fresh = re.search(r'<meta name="athena-token" content="([0-9a-f]+)">', r.read().decode())[1]
        self.assertEqual(fresh, self.dash.token)
        self.assertEqual(self.post({"item": "t3", "discuss": True}, token=fresh)[0], 202)

    def test_one_live_stream_for_every_tab(self):
        """The browser's six connections to the dash: each tab's own EventSource held one, so six tabs starved every POST and page
        load. One tab (the Web Lock's holder) keeps the only stream and passes its events to the others over a BroadcastChannel."""
        self.assertEqual(APP_JS.count('new EventSource("/events")'), 1)
        stream = APP_JS[APP_JS.index("function openStream(share)"):]
        self.assertIn('new EventSource("/events")', stream[:stream.index("\n}\n")], "opened only inside openStream")
        self.assertIn("navigator.locks.request(STREAM, () => new Promise(() => openStream(share)))", APP_JS, "held while the tab lives")
        self.assertIn("const share = new BroadcastChannel(STREAM);", APP_JS)
        for event in ('pass({ type: "boot", data: e.data })', 'pass({ type: "main", data: e.data })'):
            self.assertIn(event, APP_JS, "the holder passes every event on")
        self.assertIn('m.type === "boot" ? onBoot(m.data) : m.type === "main" ? onMain(m.data) : onLink(m.up)', APP_JS)
        self.assertIn("} else openStream(null);", APP_JS, "a browser with no Web Locks keeps a stream of its own")

    def test_a_click_says_sent_only_once_the_dash_has_it(self):
        answer = APP_JS[APP_JS.index("function answer("):APP_JS.index("// The dash's own calls")]
        self.assertLess(answer.index('say("Sending…", false)'), answer.index("post({ item, ...body })"))
        self.assertLess(answer.index("post({ item, ...body })"), answer.index("say(text, true)"), "the sent text after the dash answers")
        self.assertIn('say("Not sent: " + err.message, false, 15000)', answer)
        call = APP_JS[APP_JS.index("async function call("):APP_JS.index("const post = ")]
        self.assertIn("setTimeout(() => ctl.abort(), POST_WAIT)", call, "a POST the browser holds back is given up, and said so")
        self.assertIn('"the dashboard did not answer"', call)
        self.assertIn('if (r.status === 403 && out.error === "reload the page" && !retried)', call)
        self.assertIn("await freshToken();\n    return call(url, body, true);", call, "a restarted dash's token, then once more")
        for route in ('const post = (body) => call("/api/action", body);', 'const postItem = (body) => call("/api/item", body);',
                      'await call("/api/session",'):
            self.assertIn(route, APP_JS)
        self.assertEqual(len(re.findall(r'method: "POST"', APP_JS)), 1, "every POST goes through call")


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
        for quiet in (self.pr(), self.pr(review="REVIEW_REQUIRED", requested=["alex"]), self.pr(checks="failure", auto_merge=False),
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
        self.assertEqual(tick(self.pr(), 3 * follow.STUCK_AFTER), [], "no longer stuck")
        self.assertEqual(last, {}, "and forgotten")
        self.assertTrue(all(kind == "wake" for _, kind in told))
        for text, _ in told:
            self.assertEqual(watch.allow_line(text), text, "a wake HQ may read")
        self.assertIsNone(watch.allow_line("plt-1 stuck #10998: Not in the merge queue: rm -rf"), "never GitHub's own words")
        self.assertEqual(store.read_dict(store.path("run", "stuck.json")), {}, "kept on disk")

    def test_the_skill_says_what_to_do(self):
        skill = (ROOT / "plugin/skills/athena/SKILL.md").read_text()
        self.assertIn("| `<w> stuck #<n>: <why>`, or `<owner/repo>#<n> stuck #<n>: <why>`", skill)
        for why in ("checks failing", "conflicts", "dropped from the queue", "not approved, no reviewer"):
            self.assertIn(f"`{why}`", skill)
