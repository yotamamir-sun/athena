"""INFLIGHT-SPLIT: In flight splits into Working (a worker runs right now) and Waiting (nobody does), and each Waiting row says
what it waits on, so an all-idle fleet no longer looks busy. The human (2026-11-30): "how comes there is so much things in in
flight while absolutely everyone is idle"."""
from harness import Case

from athena.caps.dash import page
from athena.caps.dash.page import unix
from athena.caps.dash.state import Ask, Hook, Move, PR, Snapshot, Stack, Watch, WatchWorker, Worker, pr_key
from athena.caps.dash.view import WAIT_IDLE, build

NOW = 1791500000


def snap() -> Snapshot:
    return Snapshot(hooks={}, watch=Watch(ts=NOW, prs={}))


def live(s, name, state, summary="", pr=None, background=0):
    s.workers.append(Worker(name=name, state="live", updated=NOW - 600, branch=f"b-{name}"))
    s.hooks[name] = Hook(state=state, summary=summary, ts=NOW - 600, background=background)
    if pr is not None:
        s.watch.workers[name] = WatchWorker(pr=pr)


def pr(n, label="", kind="", **kw) -> PR:
    p = PR(number=n, url=f"https://github.com/acme/web/pull/{n}", state="OPEN", title=f"change {n}", head=f"sha{n}", branch=f"b{n}",
           base="main", **kw)
    if kind:
        p.move = Move(label=label, kind=kind)
    return p


def follow(s, p):
    s.watch.prs[pr_key(p.url)] = p


def ask(id_, next_, kind="request", workers=(), pr_="", **kw) -> Ask:
    return Ask(id=id_, kind=kind, next=next_, name=id_.title(), text=f"{id_} text", workers=list(workers), pr=pr_,
               created=NOW - 3600, updated=NOW - 3600, **kw)


def row(rows, key):
    for it in rows:
        if key in (it.id, it.id[2:], it.id[4:]) or it.raw_pr is not None and pr_key(it.raw_pr.url) == key:
            return it
    raise AssertionError(f"no row {key} in {[it.id for it in rows]}")


def reasons(v) -> dict:
    return {it.id: it.reason for it in v.waiting}


class FlightSplitTest(Case):
    def test_one_working_worker_and_every_idle_thing_waiting(self):
        """The acceptance fixture: one worker runs; every other row, idle workers, PRs and items, is Waiting with its reason."""
        s = snap()
        live(s, "run", "working", "Writing the parser tests.\nAdding a case for an empty file.")
        live(s, "slept", "idle", "Reported DONE.")
        live(s, "review", "done", "Opened the PR.")
        follow(s, pr(30, "approved · auto-merge on", "queued", review="APPROVED", auto_merge=True))
        follow(s, pr(31, "checks running", "pending", checks="pending"))
        s.asks = [ask("rollout", "colleague"), ask("codeql", "ci", kind="incident"), ask("research", "athena")]
        v = build(s, NOW, "acme")

        self.assertEqual([it.id for it in v.working], ["w-run"])
        self.assertEqual(v.working[0].detail, "Adding a case for an empty file.", "what it is doing: its latest one-line status")
        self.assertEqual(reasons(v), {
            "w-slept": WAIT_IDLE, "w-review": "athena", "pr-acme-web-30": "the merge queue", "pr-acme-web-31": "CI",
            "ask-rollout": "a colleague", "ask-codeql": "CI", "ask-research": "athena"})
        self.assertEqual(sorted(it.id for it in v.in_progress), sorted(it.id for it in v.working + v.waiting), "In flight is both")

        html = page.Page(NOW).main(v)
        working = html[html.index('<section class="group working"'):]
        working = working[:working.index("</section>")]
        waiting = html[html.index('<section class="group waiting"'):]
        waiting = waiting[:waiting.index("</section>")]
        self.assertIn('<h2 id="h-working">Working <span class="count">1</span></h2>', working)
        self.assertIn('<h2 id="h-waiting">Waiting <span class="count">7</span></h2>', waiting)
        self.assertEqual(working.count('<li id="'), 1)
        self.assertIn("Adding a case for an empty file.", working)
        self.assertEqual(waiting.count('<li id="'), 7)
        self.assertEqual(waiting.count('<span class="waits'), 7, "every Waiting row says what it waits on")
        self.assertIn('<span class="waits nudge">waits on a worker, idle</span>', waiting, "an idle worker is flagged")
        self.assertIn('<span class="waits">waits on the merge queue</span>', waiting)
        self.assertNotIn("In flight", html)

    def test_nobody_working_says_so(self):
        s = snap()
        live(s, "slept", "idle")
        v = build(s, NOW, "acme")
        html = page.Page(NOW).main(v)
        self.assertIn('<h2 id="h-working">Working <span class="count">0</span></h2>\n<p class="empty">Nobody is working.</p>', html)
        self.assertIn('<h2 id="h-waiting">Waiting <span class="count">1</span></h2>', html)

    def test_working_is_a_running_worker_or_its_background_work(self):
        s = snap()
        live(s, "fg", "working")
        live(s, "bg", "idle", background=2)
        live(s, "parked", "limit")
        live(s, "fresh", "starting")
        live(s, "gone", "exited")
        live(s, "stopped", "idle-unreported")
        v = build(s, NOW, "acme")
        self.assertEqual(sorted(it.id for it in v.working), ["w-bg", "w-fg"])
        self.assertEqual(row(v.working, "bg").label, "working (background)")
        self.assertEqual(reasons(v), {"w-parked": "a usage limit", "w-fresh": "a worker, starting", "w-gone": WAIT_IDLE,
                                      "w-stopped": WAIT_IDLE})

    def test_an_item_on_a_working_worker_is_working(self):
        """An item whose worker runs names that worker's row, under Working; a decision left to the worker joins it there too."""
        s = snap()
        live(s, "run", "working", "Porting the band.")
        s.asks = [ask("palette", "worker", workers=["run"]), ask("which", "worker", kind="decision", workers=["run"])]
        v = build(s, NOW, "acme")
        self.assertEqual(sorted(it.id for it in v.working), ["ask-which", "w-run"])
        self.assertEqual(row(v.working, "run").href, "/item/palette")
        self.assertEqual(v.waiting, [])

    def test_next_worker_on_an_idle_or_exited_worker_flags_a_nudge(self):
        """next worker, but nobody works it: HQ usually owes the worker a nudge."""
        for state in ("idle", "exited", "idle-unreported"):
            s = snap()
            live(s, "slept", state)
            s.asks = [ask("palette", "worker", workers=["slept"]), ask("orphan", "worker", workers=["retired-one"])]
            v = build(s, NOW, "acme")
            self.assertEqual(v.working, [], state)
            self.assertEqual(reasons(v), {"w-slept": WAIT_IDLE, "ask-orphan": WAIT_IDLE}, state)
            self.assertTrue(all(it.nudge for it in v.waiting), state)
            self.assertEqual(row(v.waiting, "slept").href, "/item/palette", "the item names the worker's row")

    def test_a_teammates_review(self):
        s = snap()
        live(s, "slept", "idle", pr=pr(40, requested=["alex"]))  # GitHub's PR, its move not yet worked out
        s.asks = [ask("look", "reviewer")]
        v = build(s, NOW, "acme")
        self.assertEqual(reasons(v), {"w-slept": "a teammate's review", "ask-look": "a teammate's review"})
        self.assertFalse(any(it.nudge for it in v.waiting), "a worker that waits on a reviewer owes nothing")

    def test_the_merge_queue(self):
        s = snap()
        follow(s, pr(50, "approved · in merge queue", "queued", review="APPROVED", queued=True))
        live(s, "slept", "idle", pr=pr(51, review="APPROVED", auto_merge=True))
        v = build(s, NOW, "acme")
        self.assertEqual(reasons(v), {"pr-acme-web-50": "the merge queue", "w-slept": "the merge queue"})

    def test_a_registered_prerequisite_merging(self):
        s = snap()
        follow(s, pr(60, "awaiting review · alex", "awaiting"))
        follow(s, pr(61, "no reviewer requested", "unrequested"))
        s.watch.prs["acme/web#61"].move.needs = True
        s.stacks = [Stack(repo="acme/web", prs=[60, 61])]
        v = build(s, NOW, "acme")
        self.assertEqual(reasons(v), {"pr-acme-web-61": "#60 merging"})
        html = page.Page(NOW).item(v.waiting[0])
        self.assertIn('<span class="waits">waits on #60 merging</span>', html)
        self.assertEqual(html.count('class="waits'), 1, "says it once")

    def test_a_colleague_ci_and_athena(self):
        s = snap()
        s.asks = [ask("thread", "colleague"), ask("oom", "ci", kind="incident"), ask("promise", "athena", kind="promise"),
                  ask("customer", "customer")]
        follow(s, pr(70, "checks running", "pending", checks="pending"))
        follow(s, pr(71, "in review · athena", "reviewing"))
        v = build(s, NOW, "acme")
        self.assertEqual(reasons(v), {"ask-thread": "a colleague", "ask-oom": "CI", "ask-promise": "athena", "ask-customer": "a customer",
                                      "pr-acme-web-70": "CI", "pr-acme-web-71": "athena"})
        self.assertEqual(v.working, [])

    def test_a_snoozed_decision_of_yours(self):
        """An item tied to a decision the human snoozed waits on that decision, until its snooze is up."""
        s = snap()
        live(s, "slept", "idle")
        until = NOW + 20 * 3600
        s.asks = [ask("which", "you", kind="decision", workers=["slept"], snooze_until=until, snoozed_at=NOW - 60),
                  ask("rollout", "athena", pr_="acme/web#80"),
                  ask("merge", "you", kind="decision", pr_="acme/web#80", snooze_until=until, snoozed_at=NOW - 60)]
        v = build(s, NOW, "acme")
        want = "a decision of yours, snoozed until " + page.at(unix(until), unix(NOW))
        self.assertEqual(reasons(v), {"w-slept": want, "ask-rollout": want})
        self.assertEqual(v.snoozed, 2, "the decisions themselves stay off the page")
        self.assertFalse(any(it.nudge for it in v.waiting))
        s.asks[0].snooze_until = NOW - 1  # its snooze is up: the decision is back in Needs you, and the worker waits again
        v = build(s, NOW, "acme")
        self.assertEqual(reasons(v)["w-slept"], WAIT_IDLE)

    def test_a_merged_pr_item_is_not_waiting(self):
        """Ready for you keeps an item whose PR merged; Waiting never shows it."""
        s = snap()
        follow(s, PR(number=90, url="https://github.com/acme/web/pull/90", state="MERGED"))
        s.asks = [ask("ship", "athena", pr_="acme/web#90")]
        v = build(s, NOW, "acme")
        self.assertEqual(v.waiting, [])
        self.assertEqual([it.id for it in v.ready], ["ask-ship"])

    def test_the_dash_fixture(self):
        """The page fixture's In flight: two workers run, the rest wait, each on what athena knows."""
        from harness import ROOT
        from athena.caps.dash import state
        v = build(state.Store(ROOT / "tests" / "fixtures" / "dash" / "state").load(), NOW, "acme")
        self.assertEqual([it.id for it in v.working], ["w-abc-109", "w-abc-101"])
        self.assertEqual(reasons(v), {"w-abc-103": "athena",  # it reported done (with a4 on it, next worker): HQ reviews
                                      "w-abc-107": WAIT_IDLE, "ask-a9": "CI", "ask-a12": "athena", "pr-acme-web-909": "#908 merging"})
        self.assertEqual([it.id for it in v.waiting if it.nudge], ["w-abc-107"])

    def test_an_idle_worker_never_reads_working(self):
        """A live worker's PR says "working" until the worker reports; once the worker is idle, its Waiting row says idle."""
        s = snap()
        live(s, "slept", "idle", pr=pr(95, "working", "working"))
        v = build(s, NOW, "acme")
        it = row(v.waiting, "slept")
        self.assertEqual((it.label, it.reason, it.nudge), ("idle", WAIT_IDLE, True))

    def test_only_a_decision_of_yours_counts(self):
        s = snap()
        live(s, "slept", "idle")
        s.asks = [ask("which", "athena", kind="decision", workers=["slept"], snooze_until=NOW + 3600, snoozed_at=NOW - 60)]
        self.assertEqual(reasons(build(s, NOW, "acme"))["w-slept"], WAIT_IDLE)
