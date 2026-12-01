"""The dash's Tickets view (athena/caps/dash/tickets.py): where a ticket comes from, the view of tickets and their PRs, and the main
screen filtered to one ticket. tests/fixtures/dash/tickets is a state dir with one ticket of each shape: ABC-201 with one PR, ABC-202
with two (one merged, one open), ABC-203 with a branch and no PR yet, ABC-204 named by a PR title only, ABC-205 two stacked PRs,
and athena-tickets, a worker with no ticket."""
import re
import shutil
import threading
import urllib.request

from harness import ROOT, Case

from athena.caps.dash import page, server, state, tickets, view
from athena.caps.dash.state import PR, Ask, HistoryEntry, Link, Snapshot, Watch, WatchWorker, Worker

FIXTURE = ROOT / "tests" / "fixtures" / "dash" / "tickets"
NOW = 1791500000


def index(s: Snapshot, now=NOW):
    v = view.build(s, now, "acme")
    return v, tickets.build(s, v, now, "acme")


def fixture():
    return index(state.Store(FIXTURE).load())


def row_of(html: str, row_id: str) -> str:
    """A row's markup: from its <li id> to the next row's (nested lists carry no id)."""
    start = html.find(f'<li id="{row_id}"')
    if start < 0:
        return ""
    end = html.find('<li id="', start + 1)
    return html[start:end if end > 0 else len(html)]


class Sources(Case):
    """Each place a ticket comes from, and a worker with none."""

    def test_ledger_linear_any_prefix_and_any_case(self):
        self.assertEqual(tickets.from_linear("plt-1845"), {"PLT-1845"})
        self.assertEqual(tickets.from_linear("ABC-097"), {"ABC-97"})
        self.assertEqual(tickets.from_linear("not a ticket"), set())
        s = Snapshot(workers=[Worker(name="w1", linear="PLT-7", state="live", updated=NOW)])
        _, idx = index(s)
        self.assertEqual(idx.by_worker, {"w1": {"PLT-7"}})
        self.assertEqual([t.id for t in idx.shown], ["PLT-7"])

    def test_branch_of_a_known_prefix_with_or_without_its_dash(self):
        self.assertEqual(tickets.from_branch("you/plt-1845-sign-in", {"PLT"}), {"PLT-1845"})
        self.assertEqual(tickets.from_branch("plt1845", {"PLT"}), {"PLT-1845"})
        self.assertEqual(tickets.from_branch("yotam/PLT-12", {"PLT"}), {"PLT-12"})
        self.assertEqual(tickets.from_branch("fix-2", {"PLT"}), set(), "an unknown prefix is never a ticket")
        self.assertEqual(tickets.from_branch("you/plt-1845-x", set()), set())
        # A worker with no --linear takes its branch's ticket once another source showed the prefix.
        s = Snapshot(workers=[Worker(name="a", linear="PLT-1", state="live", updated=NOW),
                              Worker(name="b", branch="you/plt-22-faster", state="live", updated=NOW)])
        _, idx = index(s)
        self.assertEqual(idx.by_worker["b"], {"PLT-22"})

    def test_pr_title_lead_shows_its_prefix_and_text_needs_a_known_one(self):
        self.assertEqual(tickets.from_title_lead("PLT-1234: Sign-in"), {"PLT-1234"})
        self.assertEqual(tickets.from_title_lead("[PLT-9] Docs"), {"PLT-9"})
        self.assertEqual(tickets.from_title_lead("Move to UTF-8"), set())
        self.assertEqual(tickets.from_text("Fixes PLT-12 and moves to UTF-8", {"PLT"}), {"PLT-12"})
        url = "https://github.com/acme/web/pull/3"
        s = Snapshot(watch=Watch(ts=NOW, prs={"acme/web#3": PR(number=3, url=url, title="PLT-3: One", state="OPEN"),
                                               "acme/web#4": PR(number=4, url=url[:-1] + "4", title="Two, after PLT-3", state="OPEN"),
                                               "acme/web#5": PR(number=5, url=url[:-1] + "5", title="UTF-8 output", state="OPEN")}))
        _, idx = index(s)
        self.assertEqual(idx.by_pr, {"acme/web#3": {"PLT-3"}, "acme/web#4": {"PLT-3"}})
        self.assertEqual([p.text for p in idx.tickets["PLT-3"].prs], ["web#3", "web#4"])
        self.assertEqual(idx.tickets["PLT-3"].title, "One", "a ticket with no --title takes its PR's title, less the id")

    def test_pr_branch_and_owner(self):
        s = Snapshot(workers=[Worker(name="w", linear="PLT-8", state="retired", updated=NOW - 60)],
                     history=[HistoryEntry(ts=NOW - 60, name="w", pr=PR(number=9, url="https://github.com/acme/api/pull/9", state="MERGED"))],
                     watch=Watch(ts=NOW, prs={"acme/api#10": PR(number=10, url="https://github.com/acme/api/pull/10", state="OPEN",
                                                               branch="you/plt-8-more")}))
        _, idx = index(s)
        self.assertEqual(idx.by_pr, {"acme/api#9": {"PLT-8"}, "acme/api#10": {"PLT-8"}})
        self.assertEqual([(p.text, p.state) for p in idx.tickets["PLT-8"].prs], [("api#9", "merged"), ("api#10", "open")])

    def test_item_fields(self):
        """An item's text, its Linear links, its PR and its workers each name its tickets."""
        s = Snapshot(workers=[Worker(name="w", linear="PLT-1", state="live", updated=NOW)],
                     watch=Watch(ts=NOW, prs={"acme/web#5": PR(number=5, url="https://github.com/acme/web/pull/5", title="PLT-5: x",
                                                              state="OPEN")}),
                     asks=[Ask(id="by-text", kind="result", next="you", name="n", text="PLT-1 is done; UTF-8 too", created=NOW),
                           Ask(id="by-link", kind="result", next="you", name="n", text="see the spec", created=NOW,
                               links=[Link(title="spec", url="https://linear.app/acme/issue/OPS-4")]),
                           Ask(id="by-pr", kind="request", next="athena", name="n", text="look again", pr="acme/web#5", created=NOW),
                           Ask(id="by-worker", kind="request", next="athena", name="n", text="nudge it", workers=["w"], created=NOW),
                           Ask(id="none", kind="result", next="you", name="n", text="nothing here", created=NOW)])
        _, idx = index(s)
        self.assertEqual(idx.by_item, {"by-text": {"PLT-1"}, "by-link": {"OPS-4"}, "by-pr": {"PLT-5"}, "by-worker": {"PLT-1"}})
        self.assertEqual(idx.tickets["PLT-1"].items, ["by-text", "by-worker"])

    def test_a_worker_with_no_ticket_has_none(self):
        """athena's own workers (athena-*) carry no --linear, and their branches name no ticket."""
        s = Snapshot(workers=[Worker(name="plt", linear="PLT-1", state="live", updated=NOW),
                              Worker(name="athena-tickets", branch="yotam/tickets-view", state="live", updated=NOW)],
                     watch=Watch(ts=NOW, workers={"athena-tickets": WatchWorker(state="working", pr=PR(
                         number=7, url="https://github.com/me/athena/pull/7", title="Tickets view", state="OPEN", branch="yotam/tickets-view"))}))
        v, idx = index(s)
        self.assertNotIn("athena-tickets", idx.by_worker)
        self.assertNotIn("me/athena#7", idx.by_pr)
        self.assertEqual(list(idx.tickets), ["PLT-1"])
        tickets.mark(v, idx)
        rows = {it.id: it for g in (v.needs_you, v.in_progress, v.done, v.awaiting) for it in g}
        self.assertEqual(rows["w-athena-tickets"].tickets, [])
        self.assertNotIn("data-tickets", row_of(page.Page(NOW).main(v), "w-athena-tickets"))

    def test_the_filter_takes_a_ticket_id_only(self):
        self.assertEqual(tickets.filter_id("abc-201"), "ABC-201")
        self.assertEqual(tickets.filter_id("ABC-0"), "")
        self.assertEqual(tickets.filter_id('x" onmouseover="1'), "")


class View(Case):
    """The fixture rendered: each ticket with its PRs and their state."""

    def test_fixture_render(self):
        v, idx = fixture()
        html = page.Page(NOW).tickets_main(idx, "list")
        self.assertEqual([t.id for t in idx.shown], ["ABC-202", "ABC-206", "ABC-203", "ABC-204", "ABC-201", "ABC-205", "ABC-207"])
        self.assertNotIn("athena-tickets", html)

        one = row_of(html, "t-abc-201")  # one PR
        self.assertIn('<a href="/?ticket=ABC-201"', one)
        self.assertIn("Sign-in remembers the last workspace", one)
        self.assertEqual(one.count('class="pr-line"'), 1)
        self.assertIn('web#41</a> <span class="state open">open</span>', one)
        self.assertIn("abc-201 · awaiting review · alex", one, "its live worker and where it stands")
        for part in ("reviewers alex", "auto-merge on", "not in merge queue", "no approvals", "checks green"):
            self.assertIn(part, one, "an open PR shows Awaiting review's status split")
        self.assertIn('href="https://linear.app/acme/issue/ABC-201"', one)

        two = row_of(html, "t-abc-202")  # two PRs, one merged, one open
        self.assertEqual(two.count('class="pr-line"'), 2)
        self.assertIn('api#77</a> <span class="state merged">merged</span>', two)
        self.assertIn('api#80</a> <span class="state open">open</span>', two)
        self.assertIn('<li class="bad">', two, "its open PR's failing checks hold it back")
        self.assertIn("stuck: checks failing", two, "its open PR fails its checks and no worker has it: stuck, and why")
        self.assertIn("1 open item", two)

        branch = row_of(html, "t-abc-203")  # a branch, no PR
        self.assertEqual(branch.count('class="pr-line"'), 0)
        self.assertIn('<li class="branch"><span class="kind">branch</span> <span class="code">you/abc-203-dark</span> <span>web</span> '
                      '<span class="state none">no PR yet</span></li>', branch)
        self.assertIn("working, no PR yet", branch)

        stacked = row_of(html, "t-abc-205")
        self.assertIn('web#51</a> <span class="state open">open</span> <span class="title">Billing export, step 2: email the link</span> '
                      '<span class="waits">waits on #50</span>', stacked)
        self.assertIn("Document the retry schedule", row_of(html, "t-abc-204"), "a ticket named by its PR's title alone")

    def test_a_draft_shows_its_checks_and_a_closed_one_says_so(self):
        s = Snapshot(workers=[Worker(name="w", linear="PLT-1", state="live", updated=NOW)],
                     watch=Watch(ts=NOW, workers={"w": WatchWorker(state="working", pr=PR(number=2, url="https://github.com/a/b/pull/2",
                                                                                         state="OPEN", draft=True, checks="pending"))},
                                 prs={"a/b#1": PR(number=1, url="https://github.com/a/b/pull/1", title="PLT-1: first try", state="CLOSED")}))
        _, idx = index(s)
        html = page.Page(NOW).tickets_main(idx)
        self.assertIn('b#1</a> <span class="state closed">closed</span>', html)
        self.assertIn('b#2</a> <span class="state draft">draft</span> <span class="checks pending">checks running</span>', html)
        self.assertEqual(idx.tickets["PLT-1"].state, "draft")

    def test_a_pr_known_by_its_url_alone_is_unknown_not_open(self):
        """A retirement with no PR summary records only the URL: that PR is neither open nor keeps its ticket in the view."""
        old = NOW - view.DONE_WINDOW - 60
        s = Snapshot(workers=[Worker(name="w", linear="PLT-1", state="retired", updated=old)],
                     history=[HistoryEntry(ts=old, name="w", pr=PR(url="https://github.com/a/b/pull/3", number=3))])
        _, idx = index(s)
        self.assertEqual([(p.state, p.split) for p in idx.tickets["PLT-1"].prs], [("unknown", [])])
        self.assertFalse(idx.tickets["PLT-1"].active)
        self.assertEqual(idx.tickets["PLT-1"].state, "PR state unknown")
        self.assertEqual(idx.shown, [])

    def test_an_old_closed_ticket_leaves_the_view(self):
        s = Snapshot(workers=[Worker(name="w", linear="PLT-1", state="retired", updated=NOW - view.DONE_WINDOW - 60)])
        _, idx = index(s)
        self.assertIn("PLT-1", idx.tickets)
        self.assertEqual(idx.shown, [])
        self.assertIn("No tickets", page.Page(NOW).tickets_main(idx))


class Served(Case):
    """/tickets, and the main screen filtered to one ticket from it."""

    def start(self):
        d = self.tmp / "tickets"
        shutil.copytree(FIXTURE, d)
        dash = server.Server(d, 0, "acme", athena=False)
        dash.now = lambda: NOW
        httpd = server.DashHTTPServer(("127.0.0.1", 0), server.make_handler(dash))
        httpd.daemon_threads = True
        dash.port = httpd.server_address[1]
        dash.refresh(True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return f"http://127.0.0.1:{dash.port}"

    def get(self, base, path) -> str:
        with urllib.request.urlopen(base + path, timeout=5) as r:
            return r.read().decode()

    def test_the_tickets_page_and_its_link(self):
        base = self.start()
        main = self.get(base, "/")
        self.assertIn('<nav class="pages" aria-label="Pages"><a href="/tickets">Tickets</a>', main)
        body = self.get(base, "/tickets")
        self.assertIn('<a href="/tickets" aria-current="page">Tickets</a>', body)
        self.assertIn('<main class="full tickets" data-view="tickets">', body)
        self.assertIn('id="t-abc-202"', body)
        fragment = self.get(base, "/tickets?fragment=1")
        self.assertTrue(fragment.startswith('<span hidden data-title="Tickets · athena">'), "a push fetches the view's <main> alone")

    def test_selecting_a_ticket_filters_the_main_screen_and_clears(self):
        """The ticket's items, PR rows and worker row carry it, every other row does not, and the chip's Clear goes back to /."""
        base = self.start()
        body = self.get(base, "/?ticket=abc-203")
        self.assertIn('<p class="ticket-filter" data-ticket="ABC-203" role="status">', body)
        self.assertIn('<a class="ticket" href="/tickets#t-abc-203">ABC-203</a> <span class="call">Dark mode for the settings page</span>', body)
        self.assertIn('<a class="pill clear" href="/" aria-label="Clear the ticket filter">', body)
        tagged = dict(re.findall(r'<li id="([^"]+)" class="[^"]*" data-search="[^"]*"(?: data-tickets="([^"]*)")?>', body))
        self.assertEqual({k for k, t in tagged.items() if "ABC-203" in t.split()}, {"w-abc-203", "ask-t1"},
                         "its worker row and its item")
        self.assertEqual(tagged["ask-t4"], "", "the UTF-8 item names no ticket")
        self.assertEqual(tagged["w-athena-tickets"], "")
        both = self.get(base, "/?ticket=ABC-202")
        tagged = dict(re.findall(r'<li id="([^"]+)" class="[^"]*" data-search="[^"]*"(?: data-tickets="([^"]*)")?>', both))
        self.assertEqual({k for k, t in tagged.items() if "ABC-202" in t.split()}, {"pr-acme-api-80", "ask-t3", "w-abc-202"},
                         "its open PR's row, the item linking its Linear issue, and its retired worker's row")
        cleared = self.get(base, "/")
        self.assertNotIn("ticket-filter", cleared)
        self.assertNotIn("ticket-filter", self.get(base, '/?ticket=%22%3E%3Cb%3E'), "a filter that is no ticket id is dropped")

    def test_a_tickets_render_that_fails_keeps_the_last_good_pages(self):
        """The Tickets view renders inside refresh's guard: a failure there never ends the poll or fails an answer."""
        base = self.start()
        good = self.get(base, "/tickets?fragment=1")
        d = self.tmp / "tickets"
        dash = server.Server(d, 0, "acme", athena=False)
        dash.now = lambda: NOW
        dash.refresh(True)
        broken = page.Page.tickets_main
        page.Page.tickets_main = lambda self, idx: (_ for _ in ()).throw(ValueError("year out of range"))
        try:
            (d / "watch.json").write_text((d / "watch.json").read_text().replace('"checks": "pending"', '"checks": "success"'))
            self.assertFalse(dash.refresh(True))
        finally:
            page.Page.tickets_main = broken
        self.assertEqual(dash.ticket_index()[1], good)

    def test_app_js_filters_by_the_chip(self):
        """app.js reads the chip's ticket and hides each row whose data-tickets lacks it; a group left empty hides (style.css)."""
        js = (ROOT / "athena/caps/dash/static/app.js").read_text()
        self.assertIn('document.querySelector(".ticket-filter")?.dataset.ticket', js)
        self.assertIn('(el.dataset.tickets || "").split(" ").includes(ticket)', js)
        self.assertIn('fullItem || ticketsPage ? refresh()', js)
        css = (ROOT / "athena/caps/dash/static/style.css").read_text()
        self.assertIn("main.ticketed :is(section.group, details.group):not(:has(li.item:not([hidden]))) { display: none; }", css)


def column_of(html: str, stage: str) -> str:
    """One board column's markup."""
    start = html.find(f'<section class="stage" data-stage="{stage}"')
    return html[start:html.find("</section>", start)] if start >= 0 else ""


def open_pr(n, **kw):
    return PR(**{"number": n, "url": f"https://github.com/acme/web/pull/{n}", "title": f"PLT-1: step {n}", "state": "OPEN", **kw})


class Board(Case):
    """The Tickets view as a board: a column per stage, left to right, each card with its worker, links and answers."""

    def test_fixture_board_one_ticket_per_column(self):
        s = state.Store(FIXTURE).load()
        s.sessions = {"abc-203": {"id": "space-203", "label": "web", "seen": True}}
        _, idx = index(s)
        html = page.Page(NOW).tickets_main(idx)
        self.assertEqual(re.findall(r'<section class="stage" data-stage="([a-z]+)"', html),
                         ["filed", "progress", "review", "stuck", "approved", "automerge", "queued", "merged"], "left to right")
        self.assertEqual(re.findall(r'<h3 id="h-stage-[a-z]+">([^<]+) <span', html),
                         ["Filed", "In progress", "In review", "Stuck", "Approved · your go", "Auto-merge on", "In merge queue", "Merged"])
        cols = {k: re.findall(r'<li id="t-([a-z0-9-]+)"', column_of(html, k)) for k, _ in tickets.STAGES}
        self.assertEqual(cols, {"filed": ["abc-206"], "progress": ["abc-203"], "review": ["abc-201", "abc-205"],
                                "stuck": ["abc-202", "abc-204"], "approved": [], "automerge": [], "queued": [], "merged": ["abc-207"]},
                         "ABC-201 has auto-merge on but no approval: in review, never queued; ABC-202's open PR fails its checks, "
                         "ABC-204's has neither an approval nor a reviewer")
        self.assertEqual(sum(len(c) for c in cols.values()), len(idx.shown), "every ticket in exactly one column")

        for t in idx.shown:
            card = row_of(html, "t-" + t.id.lower())
            self.assertIn('class="item ticket-card has-view"', card)
            self.assertIn(f'<a class="pill" href="https://linear.app/acme/issue/{t.id}" target="_blank" rel="noopener noreferrer"', card,
                          f"{t.id}'s Linear link, in a tab of its own")
            self.assertIn(f'<div class="acts ticket-acts" data-item="{t.target}"', card, f"{t.id} answers for its target")
            self.assertIn("data-discuss", card)
            self.assertIn("data-reply", card)
            for p in t.prs:
                self.assertIn(f'<a href="{p.url}" target="_blank" rel="noopener noreferrer">{p.text}</a>', card, f"{t.id}'s PR link")
        worker = row_of(html, "t-abc-203")
        self.assertIn('data-item="t1" data-session="space-203"', worker)
        self.assertIn('<button type="button" class="pill" data-show-session aria-label="Show abc-203 in Rex"', worker,
                      "its worker's Rex session, as the Rex sessions rows show one")
        self.assertNotIn("data-show-session", row_of(html, "t-abc-207"), "a retired worker has no session to show")
        self.assertNotIn('class="split"', html, "a card's column says where it stands, not the status split")
        self.assertIn('href="/tickets?view=list">List</a>', html)
        listed = page.Page(NOW).tickets_main(idx, "list")
        self.assertNotIn('class="board"', listed)
        self.assertIn('href="/tickets">Board</a><a href="/tickets?view=list" aria-current="page">List</a>', listed)
        self.assertIn('data-item="pr:acme/web#41"', row_of(listed, "t-abc-201"), "the list keeps the same answers")

    def test_a_session_gone_from_rex_is_not_offered(self):
        s = Snapshot(workers=[Worker(name="w", linear="PLT-1", state="live", updated=NOW)],
                     sessions={"w": {"id": "space-1", "seen": False}})
        _, idx = index(s)
        self.assertEqual(idx.tickets["PLT-1"].session, "")

    def test_linear_link_from_an_items_workspace_when_none_is_set(self):
        s = Snapshot(workers=[Worker(name="w", linear="PLT-1", state="live", updated=NOW)],
                     asks=[Ask(id="a", kind="result", next="you", name="n", text="x", created=NOW,
                               links=[Link(title="t", url="https://linear.app/other-ws/issue/PLT-9")])])
        v = view.build(s, NOW, "")
        idx = tickets.build(s, v, NOW, "")
        self.assertEqual(idx.tickets["PLT-1"].url, "https://linear.app/other-ws/issue/PLT-1")
        v = view.build(Snapshot(workers=s.workers), NOW, "")
        self.assertEqual(tickets.build(Snapshot(workers=s.workers), v, NOW, "").tickets["PLT-1"].url, "", "no workspace known: no link")


class Stages(Case):
    """Each column's rule, from what athena records."""

    def stage(self, **kw) -> str:
        _, idx = index(Snapshot(**kw))
        return idx.tickets["PLT-1"].stage

    def test_filed(self):
        self.assertEqual(self.stage(asks=[Ask(id="a", kind="result", next="you", name="n", text="see",
                                              links=[Link(title="t", url="https://linear.app/acme/issue/PLT-1")], created=NOW)]), "filed")
        self.assertEqual(self.stage(workers=[Worker(name="w", linear="PLT-1", state="retired", updated=NOW)]), "filed",
                         "a retired worker that left no branch or PR")
        self.assertEqual(self.stage(watch=Watch(ts=NOW, prs={"acme/web#1": PR(number=1, url="https://github.com/acme/web/pull/1",
                                                                              title="PLT-1: x", state="CLOSED")})), "filed",
                         "its only PR closed unmerged")

    def test_in_progress(self):
        self.assertEqual(self.stage(workers=[Worker(name="w", linear="PLT-1", state="live", updated=NOW)]), "progress",
                         "a live worker, no PR yet")
        self.assertEqual(self.stage(workers=[Worker(name="w", linear="PLT-1", branch="you/plt-1", state="retired", updated=NOW)]),
                         "progress", "a branch with no PR yet")
        self.assertEqual(self.stage(watch=Watch(ts=NOW, prs={"acme/web#1": open_pr(1, draft=True)})), "progress", "a draft PR")

    def test_in_review(self):
        self.assertEqual(self.stage(watch=Watch(ts=NOW, prs={"acme/web#1": open_pr(1, requested=["alex"])})), "review")
        self.assertEqual(self.stage(watch=Watch(ts=NOW, prs={"acme/web#1": open_pr(1, review="CHANGES_REQUESTED")})), "review")

    def test_approved_or_queued(self):
        for kw, col, word in (
                ({"review": "APPROVED"}, "approved", "approved · your go to merge"),
                ({"move": state.Move(kind="approved", label="approved · your go to merge", needs=True)}, "approved",
                 "approved · your go to merge"),
                ({"review": "APPROVED", "auto_merge": True}, "automerge", "approved · auto-merge on, not queued yet"),
                ({"queued": True}, "queued", "in merge queue"),
                ({"review": "APPROVED", "auto_merge": True, "queued": True}, "queued", "in merge queue")):
            self.assertEqual(self.stage(watch=Watch(ts=NOW, prs={"acme/web#1": open_pr(1, **kw)})), col, kw)
            _, idx = index(Snapshot(watch=Watch(ts=NOW, prs={"acme/web#1": open_pr(1, **kw)})))
            self.assertEqual(idx.tickets["PLT-1"].state, word, "its label says why it is in the column")

    def test_merged(self):
        self.assertEqual(self.stage(watch=Watch(ts=NOW, prs={"acme/web#1": PR(
            number=1, url="https://github.com/acme/web/pull/1", title="PLT-1: x", state="MERGED")})), "merged")
        self.assertEqual(self.stage(workers=[Worker(name="w", linear="PLT-1", state="live", updated=NOW)],
                                    watch=Watch(ts=NOW, workers={"w": WatchWorker(state="idle", pr=PR(
                                        number=2, url="https://github.com/acme/web/pull/2", state="MERGED"))})), "merged",
                         "merged, its worker not retired yet")

    def test_two_prs_one_merged_one_open_by_the_open_one(self):
        merged = PR(number=1, url="https://github.com/acme/web/pull/1", title="PLT-1: first", state="MERGED")
        self.assertEqual(self.stage(watch=Watch(ts=NOW, prs={"acme/web#1": merged, "acme/web#2": open_pr(2, requested=["alex"])})),
                         "review")
        self.assertEqual(self.stage(watch=Watch(ts=NOW, prs={"acme/web#1": merged, "acme/web#2": open_pr(2, review="APPROVED")})),
                         "approved")
        _, idx = fixture()
        self.assertEqual(idx.tickets["ABC-202"].stage, "stuck", "the fixture's api#77 merged, api#80 open and failing its checks")

    def test_two_open_prs_the_least_far_along(self):
        self.assertEqual(self.stage(watch=Watch(ts=NOW, prs={"acme/web#1": open_pr(1, review="APPROVED"),
                                                             "acme/web#2": open_pr(2, draft=True)})), "progress")

    def test_target_item_then_pr_then_worker(self):
        _, idx = fixture()
        self.assertEqual(idx.tickets["ABC-202"].target, "t3", "its open item")
        self.assertEqual(idx.tickets["ABC-201"].target, "pr:acme/web#41", "no item: its PR")
        self.assertEqual(idx.tickets["ABC-205"].target, "pr:acme/web#51", "its last PR, which its stage comes from")
        s = Snapshot(workers=[Worker(name="w", linear="PLT-1", state="live", updated=NOW)])
        self.assertEqual(index(s)[1].tickets["PLT-1"].target, "w-w", "no item, no PR: its worker")
        # A retired worker has no row to answer, on the main screen or here: its ticket offers no Reply or Discuss.
        s = Snapshot(workers=[Worker(name="w", linear="PLT-1", state="retired", updated=NOW)])
        _, idx = index(s)
        self.assertEqual((idx.tickets["PLT-1"].target, idx.answers), ("", {}))
        card = row_of(page.Page(NOW).tickets_main(idx), "t-plt-1")
        self.assertTrue(card and "data-reply" not in card and "data-discuss" not in card, card)


class Answers(Case):
    """Reply and Discuss from a ticket, and Reply on an item of every kind, reach `athena ask queue` by the answer path the main
    screen's rows use."""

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

    def post(self, body):
        import json
        req = urllib.request.Request(self.base + "/api/action", method="POST", data=json.dumps(body).encode(), headers={
            "Content-Type": "application/json", "X-Athena-Token": self.dash.token, "Origin": self.base})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode()

    def queue(self):
        from athena.caps import items
        return items.queue(now=NOW + 60)

    def test_reply_on_a_ticket_for_its_pr_item_and_worker(self):
        idx, html = self.dash.ticket_index()
        self.assertEqual(self.post({"item": "pr:acme/web#41", "text": "ABC-201: hold the merge until Friday"})[0], 202,
                         "ABC-201's PR is on Awaiting review, whose row has no Reply: the ticket's does")
        self.assertEqual(self.post({"item": "t5", "text": "scope it this week"})[0], 202, "ABC-206's promise item")
        entries = self.queue()
        self.assertEqual(entries[0]["pr"], "acme/web#41")
        self.assertEqual(entries[0]["url"], "https://github.com/acme/web/pull/41")
        self.assertEqual(entries[0]["reply"], "ABC-201: hold the merge until Friday")
        self.assertEqual(entries[1]["ask"]["name"], "Audit log export")
        self.assertEqual(entries[1]["reply"], "scope it this week")
        self.assertIn("t5", idx.answers)
        # A worker's row, when the ticket has neither item nor PR.
        (self.state / "needs-you.json").write_text('{"items": []}')
        self.dash.refresh(True)
        self.assertEqual(self.dash.ticket_index()[0].tickets["ABC-203"].target, "w-abc-203")
        self.assertEqual(self.post({"item": "w-abc-203", "text": "dark mode for settings only"})[0], 202)
        self.assertEqual({k: v for k, v in self.queue()[-1].items() if k not in ("seq", "at")},
                         {"item": "w-abc-203", "worker": "abc-203", "reply": "dark mode for settings only"})

    def test_reply_on_a_retired_workers_ticket(self):
        """ABC-207's PR merged and its worker retired: no main screen row answers for it, its ticket does."""
        self.assertEqual(self.dash.ticket_index()[0].tickets["ABC-207"].target, "pr:acme/api#78")
        self.assertEqual(self.post({"item": "pr:acme/api#78", "text": "post the release note"})[0], 202)
        self.assertEqual(self.queue()[-1]["reply"], "post the release note")

    def test_discuss_on_a_ticket(self):
        self.assertEqual(self.post({"item": "pr:acme/web#41", "discuss": True})[0], 202)
        entry = self.queue()[-1]
        self.assertEqual((entry["pr"], entry.get("discuss")), ("acme/web#41", True))
        self.assertNotIn("reply", entry)

    def test_a_retired_workers_row_takes_no_answer_from_its_ticket(self):
        (self.state / "needs-you.json").write_text('{"items": []}')
        self.dash.refresh(True)
        self.assertEqual(self.post({"item": "w-abc-207", "text": "x"})[0], 422, "ABC-207 answers for its PR, never its retired worker")
        self.assertEqual(self.post({"item": "w-abc-202", "discuss": True})[0], 422)

    def test_a_ticket_answers_only_reply_and_discuss_and_only_for_its_target(self):
        self.assertEqual(self.post({"item": "pr:acme/api#78", "option": "go", "head": "0078abcdef12"})[0], 422)
        self.assertEqual(self.post({"item": "pr:acme/web#999", "text": "x"})[0], 422, "no ticket's target")
        self.assertEqual(self.post({"item": "pr:acme/api#78", "text": "x", "rule": True})[0], 422)

    def test_a_decision_from_its_ticket_takes_one_answer_at_a_time(self):
        self.assertEqual(self.dash.ticket_index()[0].tickets["ABC-203"].target, "t1")
        self.assertEqual(self.post({"item": "t1", "text": "settings only"})[0], 202)
        self.dash.refresh(True)
        self.assertEqual(self.post({"item": "t1", "text": "and the whole app later"})[0], 409, "as from its row")

    def test_reply_on_an_item_of_every_kind(self):
        main = self.dash.snapshot()[0]
        kinds = {"t1": "decision", "t2": "request", "t3": "result", "t5": "promise", "t6": "incident"}
        for item_id in kinds:
            row = row_of(main, "ask-" + item_id)
            self.assertIn(f'data-item="{item_id}"', row, f"{kinds[item_id]}'s row has its pills")
            self.assertIn("data-reply", row, f"a {kinds[item_id]} offers Reply on the main screen")
        for item_id, kind in kinds.items():
            self.assertEqual(self.post({"item": item_id, "text": f"about the {kind}"})[0], 202, kind)
        entries = {e["item"]: e for e in self.queue()}
        for item_id, kind in kinds.items():
            self.assertEqual(entries[item_id]["reply"], f"about the {kind}")
            self.assertEqual(entries[item_id]["ask"]["kind"], kind, "what it answers")
        self.dash.refresh(True)
        main = self.dash.snapshot()[0]
        for item_id in ("t2", "t3", "t5", "t6"):
            self.assertIn("sent to athena", row_of(main, "ask-" + item_id), "a reply never takes the item off the page")
        asks = {a.id: a for a in state.Store(self.state).load().asks}
        self.assertTrue(all(asks[i].open() for i in kinds), "nor resolves it")

    def test_reply_in_an_items_full_view(self):
        with urllib.request.urlopen(self.base + "/item/t3", timeout=5) as r:
            body = r.read().decode()
        self.assertIn('<div class="acts bar" data-item="t3">', body)
        self.assertIn("data-reply", body)
        self.assertNotIn("data-option", body, "an item that is no decision offers no options in its bar")


class Escaping(Case):
    def test_a_hostile_ticket_is_escaped_everywhere(self):
        evil = '<script>alert(1)</script>"\'&'
        s = Snapshot(workers=[Worker(name="w", linear="PLT-1", title=evil, branch="you/plt-1-" + evil, state="live", updated=NOW)],
                     sessions={"w": {"id": 'sp"><b>', "seen": True}},
                     watch=Watch(ts=NOW, prs={"acme/web#2": PR(number=2, url="javascript:alert(1)//github.com/acme/web/pull/2",
                                                              title="PLT-1: " + evil, state="OPEN"),
                                              "acme/web#3": open_pr(3, title="PLT-1: " + evil, branch=evil)}),
                     asks=[Ask(id="a", kind="result", next="you", name=evil, text="PLT-1 " + evil, created=NOW)])
        v, idx = index(s)
        for mode in ("board", "list"):
            html = page.Page(NOW).tickets_main(idx, mode)
            self.assertNotIn("<script>", html, mode)
            self.assertNotIn('"><b>', html, mode)
            self.assertNotIn("javascript:", html, mode)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;&#34;&#39;&amp;", html, mode)
        main = page.Page(NOW).main(v)
        self.assertNotIn("<script>", main)
