"""Every main screen row shows its PR and its Linear ticket as links on its title line, which never gives way to the row's pills,
so either opens GitHub or Linear in a tab of its own without opening the athena item."""
import re
import shutil

from harness import ROOT, Case

from athena.caps.dash import page, server, state, tickets, view
from athena.caps.dash.state import PR, Ask, Hook, Move, Snapshot, Watch, WatchWorker, Worker

FIXTURE = ROOT / "tests" / "fixtures" / "dash" / "tickets"
NOW = 1791500000
NEW_TAB = 'target="_blank" rel="noopener noreferrer"'


def rendered(s: Snapshot, workspace="acme") -> str:
    """The main screen as the server builds it: the view, its tickets, and each row's ticket links."""
    v = view.build(s, NOW, workspace)
    idx = tickets.build(s, v, NOW, workspace)
    tickets.mark(v, idx)
    view.link_tickets(v, idx)
    return page.Page(NOW).main(v)


def row_of(html: str, row_id: str) -> str:
    start = html.find(f'<li id="{row_id}"')
    if start < 0:
        return ""
    end = html.find('<li id="', start + 1)
    return html[start:end if end > 0 else len(html)]


def line_of(row: str) -> str:
    """A row's title line: what shows whether or not its pills do."""
    m = re.search(r'<p class="line">.*?</p>', row, re.S)
    return m.group(0) if m else ""


def pr_link(n, repo="acme/web") -> str:
    return f'<a class="pr" href="https://github.com/{repo}/pull/{n}" {NEW_TAB} aria-label="Open PR #{n} on GitHub">#{n}</a>'


def ticket_link(t, workspace="acme") -> str:
    return f'<a class="ticket" href="https://linear.app/{workspace}/issue/{t}" {NEW_TAB} aria-label="Open {t} in Linear">{t}</a>'


def open_pr(n, title="", move=None, **kw) -> PR:
    return PR(number=n, url=f"https://github.com/acme/web/pull/{n}", state="OPEN", title=title or f"change {n}", move=move, **kw)


class RowLinks(Case):

    def test_an_item_with_a_pr_links_it_on_its_line(self):
        """An item filed with --pr shows the PR's number on its own line, beside its pills, as a link to GitHub."""
        s = Snapshot(hooks={}, asks=[Ask(id="a1", kind="request", next="you", name="Look at the export", text="Look at it",
                                         pr="acme/web#7", created=NOW - 60, updated=NOW - 60)])
        row = row_of(rendered(s), "ask-a1")
        self.assertIn(pr_link(7), line_of(row), row)

    def test_a_worker_row_links_its_pr_and_its_ticket(self):
        s = Snapshot(hooks={}, workers=[Worker(name="abc-5", linear="abc-5", state="live", title="Export", updated=NOW)],
                     watch=Watch(ts=NOW, workers={"abc-5": WatchWorker(state="working", pr=open_pr(5, draft=True))}))
        line = line_of(row_of(rendered(s), "w-abc-5"))
        self.assertIn(ticket_link("ABC-5"), line)
        self.assertIn(f'<a class="pr" href="https://github.com/acme/web/pull/5" {NEW_TAB} aria-label="Open PR #5 on GitHub">#5 draft</a>',
                      line)

    def test_a_pr_row_links_its_pr_and_the_ticket_its_title_names(self):
        p = open_pr(12, "ABC-12: keep the column order", Move(label="checks failing", kind="failing", needs=True))
        s = Snapshot(hooks={}, watch=Watch(ts=NOW, prs={"acme/web#12": p}))
        html = rendered(s)
        row = row_of(html, "pr-acme-web-12")
        self.assertIn('<section class="group needs"', html)
        self.assertIn(ticket_link("ABC-12") + pr_link(12), line_of(row), row)

    def test_a_ticket_from_an_items_text_or_a_branch_is_linked(self):
        """A ticket named by an item's Linear link, or by a worker's branch once its team prefix is known, links Linear too."""
        s = Snapshot(hooks={}, workers=[Worker(name="abc-1", linear="ABC-1", state="live", updated=NOW),
                                        Worker(name="w2", branch="you/abc-2-dark", state="live", updated=NOW)],
                     asks=[Ask(id="a1", kind="result", next="you", name="Spec written",
                               text="See https://linear.app/acme/issue/ABC-9 for it", created=NOW - 60, updated=NOW - 60)])
        html = rendered(s)
        self.assertIn(ticket_link("ABC-9"), line_of(row_of(html, "ask-a1")))
        self.assertIn(ticket_link("ABC-2"), line_of(row_of(html, "w-w2")))

    def test_the_workspace_comes_from_the_items_links_when_none_is_set(self):
        """With no workspace configured, the one an item's Linear link names links every row's ticket."""
        s = Snapshot(hooks={}, workers=[Worker(name="abc-1", linear="ABC-1", state="live", updated=NOW)],
                     asks=[Ask(id="a1", kind="result", next="you", name="Spec", text="https://linear.app/sunsecurity/issue/ABC-9",
                               created=NOW - 60, updated=NOW - 60)])
        self.assertIn(ticket_link("ABC-1", "sunsecurity"), line_of(row_of(rendered(s, ""), "w-abc-1")))

    def test_without_any_workspace_the_ticket_shows_unlinked(self):
        s = Snapshot(hooks={}, workers=[Worker(name="abc-1", linear="ABC-1", state="live", updated=NOW)])
        line = line_of(row_of(rendered(s, ""), "w-abc-1"))
        self.assertIn('<span class="ticket">ABC-1</span>', line)
        self.assertNotIn("linear.app", line)

    def test_an_item_on_a_worker_row_brings_its_pr(self):
        """An item shown on its worker's row (its move is the worker's) gives that row its PR when the worker has none yet."""
        s = Snapshot(hooks={}, workers=[Worker(name="w1", state="live", updated=NOW)],
                     asks=[Ask(id="a1", kind="request", next="worker", name="Fix it", text="Fix it", pr="acme/web#8", workers=["w1"],
                               created=NOW - 60, updated=NOW - 60)])
        self.assertIn(pr_link(8), line_of(row_of(rendered(s), "w-w1")))

    def test_the_items_pr_on_a_worker_row_is_shown_only(self):
        """The item's PR is linked on the worker row's line, nothing more: the row still waits on its idle worker, not the PR's CI."""
        s = Snapshot(hooks={"w1": Hook(state="idle")}, workers=[Worker(name="w1", state="live", updated=NOW)],
                     watch=Watch(ts=NOW, prs={"acme/web#8": open_pr(8, checks="pending")}),
                     asks=[Ask(id="a1", kind="request", next="worker", name="Fix it", text="Fix it", pr="acme/web#8", workers=["w1"],
                               created=NOW - 60, updated=NOW - 60)])
        v = view.build(s, NOW, "acme")
        row = next(it for it in v.waiting if it.id == "w-w1")
        self.assertEqual((row.reason, row.nudge, row.pr), (view.WAIT_IDLE, True, None))
        self.assertIn(pr_link(8), line_of(page.Page(NOW).item(row)))

    def test_the_meta_line_keeps_the_prs_state_not_its_number(self):
        """The line says the PR; the meta line, which gives way to the pills, keeps only how it stands."""
        s = Snapshot(hooks={}, workers=[Worker(name="abc-5", linear="abc-5", state="live", updated=NOW)],
                     watch=Watch(ts=NOW, workers={"abc-5": WatchWorker(state="working", pr=open_pr(5, checks="failure"))}))
        row = row_of(rendered(s), "w-abc-5")
        meta = re.search(r'<p class="meta">.*?</p>', row, re.S).group(0)
        self.assertIn('<span class="pr"><span class="checks failure">checks failing</span></span>', meta)
        self.assertNotIn("github.com", meta)
        self.assertNotIn("ABC-5", meta)

    def test_every_link_on_a_line_opens_a_tab_of_its_own(self):
        html = page.Page(NOW).main(view.build(state.Store(FIXTURE).load(), NOW, "acme"))
        for line in re.findall(r'<p class="line">.*?</p>', html, re.S):
            for a in re.findall(r'<a class="(?:pr|ticket)"[^>]*>', line):
                self.assertIn(NEW_TAB, a)

    def test_a_click_on_a_link_never_opens_the_item(self):
        """app.js opens a row's full view on a click anywhere on it but its links, pills and fields."""
        js = (ROOT / "athena/caps/dash/static/app.js").read_text()
        self.assertIn('e.target.closest("a, button, input, label, summary, form, .acts")) return;', js)


class Served(Case):
    """The server's page: each row's tickets linked, whatever named them."""

    def test_the_served_page_links_every_rows_pr_and_ticket(self):
        d = self.tmp / "tickets"
        shutil.copytree(FIXTURE, d)
        dash = server.Server(d, 0, "acme", athena=False)
        dash.now = lambda: NOW
        dash.refresh(True)
        html = dash.snapshot()[0]
        self.assertIn(ticket_link("ABC-202"), line_of(row_of(html, "ask-t3")), "an item linking its Linear issue")
        self.assertIn(ticket_link("ABC-203"), line_of(row_of(html, "ask-t1")), "an item naming the ticket in its text")
        pr_row = line_of(row_of(html, "pr-acme-api-80"))
        self.assertIn(ticket_link("ABC-202"), pr_row, "a PR row by its PR's ticket")
        self.assertIn(pr_link(80, "acme/api"), pr_row)
        self.assertIn(ticket_link("ABC-203"), line_of(row_of(html, "w-abc-203")), "a worker row")
