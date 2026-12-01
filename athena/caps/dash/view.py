"""The snapshot sorted into the page's groups, as the old athena dash built them (its dash/view.go, awaiting.go and items.go):
Needs you, Ready for you, Awaiting review, In flight (shown as Working and Waiting), Done today. Pure over the snapshot and the
time."""
import html
import re
import time
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from athena.caps.dash.state import (LINKS, OPTIONS_MAX, PR_KEY_URL, REPO_SLUG, UNDO_DEFAULT, Ask, Hook, Option, PR, Report,
                                        Snapshot, clip, pr_key)

DONE_WINDOW = 14 * 24 * 3600  # a retired worker stays under Done no longer than this
DONE_MAX = 12
STALE_AFTER = 120  # seconds after which watch.json's PR state is shown with its age
FETCH_STALE = 600  # seconds after which a live worker's PR, as GitHub was last asked, is shown with its age
REVIEW_REQUESTS_MAX = 10
STUCK_AFTER = 600  # seconds a queued answer may wait for athena before its item shows again
STUCK_WHY = "athena hasn't picked this up yet"
DEFAULT_AFTER = 12 * 3600
AWAY_AFTER = 2 * 3600
HEALTH_STALE = 180
DONE_TODAY = 24 * 3600
NEEDS_SHOWN = 7
REPORT_ITEM_MAX = 80
PILL_ITEM = "pr:"
# A PR's button answers. post-open-prs is no longer offered: kept so an answer queued before Review + post replaced it still shows
# as sent. request-review is Review + post's place where no #open-prs channel is set.
SENT_TEXT = {"recheck": "re-check sent", "request-review": "review request sent", "go": "merge go sent", "post-open-prs": "posting…",
             "review-post": "review + post sent", "auto-merge": "auto-merge sent"}
SAME = {"request-review": "review-post"}  # both request the reviewers: one queued, the other waits too
HOLDS = {"go", "post-open-prs"}  # one at a time: while one is queued, no other button answer for the PR
# An item in Needs you or Ready for you says what it needs from the human ("Needed from you: ..."): its own need, else its PR's
# state, else a decision's options. One filed before `--need` with none of these says so (`athena item check-needs` lists them).
NEED_UNSTATED = "not stated: athena never said what this needs from you. Ask it in HQ, or mark it Done if nothing is left"
UNSENT = "not sent for review"  # caps/prs.py UNSENT: where #open-prs is set, a PR with a reviewer requested or a post, not both
PR_NEED = {"unrequested": "Ready to send", "failing": "Checks failing", "approved": "Approved and green", "mergeable": "Ready to merge",
           "changes": "Changes requested", "awaiting": "Waiting on review"}
# A finished --no-pr worker's row: Done queues this answer for its worker, and HQ retires it (`athena ask queue`).
RETIRE = "retire"
FINISHED_NEED = "a look at what it did, then Done: athena merges its branch if it is not merged yet, and retires it"
DOCTOR_FIX = "Install its service to run it every minute: athena services install. To check once now: athena doctor --fix."


@dataclass
class Actions:
    """What a row or full view lets the human answer from the page, each a POST to /api/action naming item."""
    item: str = ""
    options: List[Option] = field(default_factory=list)
    take_rec: Optional[Option] = None
    done: bool = False
    snooze: bool = False
    undo: str = ""
    rule: bool = False
    open: str = ""
    discuss: bool = False
    reply: bool = False
    dismiss: bool = False
    recheck: bool = False
    hides: bool = False
    for_pr: bool = False
    go: bool = False
    head: str = ""  # the PR head a go or an auto-merge is for
    open_pr: str = ""
    num: str = ""
    review_post: bool = False  # Review + post: athena requests the repo's reviewer team and posts it in #open-prs
    request_review: bool = False  # Request reviewers: the same with no #open-prs channel set, so no post
    auto_merge: bool = False  # Auto-merge: athena marks it ready and turns on auto-merge at head
    options_on_row: bool = False  # a decision with no rec: its few options are its row's one-click calls

    def row_options(self) -> list:
        """An item's row offers only its one-click calls; its options are in its full view, unless they are its few calls."""
        if len(self.options) > OPTIONS_MAX or self.open and not self.options_on_row:
            return []
        return self.options

    def on_row(self) -> bool:
        return bool(self.row_options() or self.take_rec or self.done or self.snooze or self.undo or self.open or self.reply or
                    (not self.open and self.discuss) or self.dismiss or self.recheck or self.review_post or
                    self.request_review or self.auto_merge or self.go or self.open_pr)

    def allows(self, option="", text="", discuss=False) -> bool:
        if discuss:
            return self.discuss
        if text:
            return self.reply
        if option != "dismiss" and any(o.id == option for o in self.options):
            return True  # an item's own option, even one named as a PR's button is (a send decision's Review + post, Auto-merge)
        special = {"dismiss": self.dismiss, "recheck": self.recheck, "go": self.go, UNDO_DEFAULT: bool(self.undo),
                   "review-post": self.review_post, "request-review": self.request_review, "auto-merge": self.auto_merge}
        return special.get(option, False)


@dataclass
class PRView:
    url: str = ""
    text: str = ""
    checks: str = ""
    review: str = ""
    stale_since: float = 0.0


@dataclass
class Part:
    """One part of an Awaiting review row's status split: ok (done), wait (not yet) or bad (holds the PR back)."""
    state: str = ""
    text: str = ""


@dataclass
class Item:
    """One row: an item's, a worker's or a PR's, led by its name."""
    id: str = ""
    ticket: str = ""
    ticket_url: str = ""
    name: str = ""
    href: str = ""
    call: str = ""  # HTML, already escaped
    title: str = ""
    repo: str = ""
    icon: str = ""
    badge: bool = False
    label: str = ""
    detail: str = ""
    when: float = 0.0
    due: float = 0.0
    pr: Optional[PRView] = None
    actions: Optional[Actions] = None
    sent: str = ""
    auto_at: float = 0.0
    session: str = ""  # a Rex session's id: its row offers Show
    agent: str = ""  # a worker that runs something other than Claude says what: pi

    item: str = ""
    finds: List[str] = field(default_factory=list)
    raw_pr: Optional[PR] = None
    branch: str = ""
    moved: bool = False
    rank: int = 0
    posted: bool = False
    waits_on: str = ""  # "#n": the open PR this one is stacked on
    next: str = ""  # an item's whose move it is, on its own row or the worker row it names
    workers: List[str] = field(default_factory=list)  # an item's workers
    reason: str = ""  # a Waiting row's: what it waits on
    nudge: bool = False  # it waits on an idle or exited worker: HQ usually owes it a nudge
    split: List[Part] = field(default_factory=list)  # an Awaiting review row's: where it stands in sending and merging
    tickets: List[str] = field(default_factory=list)  # the tickets it belongs to (caps/dash/tickets.py), for the ticket filter
    need: str = ""  # an item's "Needed from you" line, in Needs you and Ready for you
    carried: Optional[Actions] = None  # an item's PR's buttons (item pr:<key>), the PR's own row's, on the item's row and full view
    links: List[Tuple[str, str]] = field(default_factory=list)  # its tickets and their Linear URLs (link_tickets), for its line
    item_pr: Optional[PRView] = None  # a worker row with no PR, showing an item's: that item's --pr, linked on its line and nowhere else

    def line_pr(self) -> Optional[PRView]:
        """The PR its line links: its own, else the PR of the item it shows."""
        return self.pr if self.pr is not None else self.item_pr

    def ticket_links(self) -> List[Tuple[str, str]]:
        """The tickets its line links: each it belongs to (link_tickets), else the one its worker's --linear names."""
        return self.links or ([(self.ticket, self.ticket_url)] if self.ticket else [])

    def lead(self) -> str:
        return self.title if not self.href and self.title else self.name

    def second(self) -> str:
        if self.call:
            return self.call
        if self.href and self.title and self.title != self.name:
            return html.escape(self.title)
        return ""

    def search(self) -> str:
        parts = [self.name, self.title, self.ticket, self.repo] + list(self.finds)
        if self.id.startswith("w-"):
            parts.append(self.id[2:])
        if self.pr is not None:
            parts += [self.pr.text, pr_key(self.pr.url)]
        return " ".join(" ".join(parts).split()).lower()


@dataclass
class HealthView:
    state: str = "unknown"  # ok, bad, unknown
    text: str = ""
    title: str = ""


@dataclass
class View:
    title: str = "athena"
    health: HealthView = field(default_factory=HealthView)
    awaiting: List[Item] = field(default_factory=list)
    needs_you: List[Item] = field(default_factory=list)
    ready: List[Item] = field(default_factory=list)
    in_progress: List[Item] = field(default_factory=list)  # In flight: every row of Working and Waiting, as one list
    working: List[Item] = field(default_factory=list)  # a worker runs it right now
    waiting: List[Item] = field(default_factory=list)  # nobody does: each row says what it waits on
    done: List[Item] = field(default_factory=list)
    sessions: List[Item] = field(default_factory=list)  # athena: its Rex sessions, kept by the human
    snoozed: int = 0
    notices: List[str] = field(default_factory=list)

    actionable: Dict[str, Actions] = field(default_factory=dict)
    replies: Dict[str, Actions] = field(default_factory=dict)  # every open item but a decision: a reply reaches it on any page
    awaiting_prs: Dict[str, Item] = field(default_factory=dict)  # each Awaiting review row by its actions' item, pr:<key>
    awaiting_rows: List[Item] = field(default_factory=list)
    posted: Optional[Dict[str, float]] = None
    open_prs: bool = False  # config open_prs_channel is set: sending a PR posts it there too


def unix_local(ts: float) -> datetime:
    return datetime.fromtimestamp(ts)


def build(s: Snapshot, now: float, linear_workspace: str = "") -> View:
    """Sort the snapshot into the page's groups. now is in Unix seconds."""
    v = View(notices=list(s.notices))
    v.open_prs = bool(s.open_prs_channel)
    if s.open_prs_channel and s.posted is not None:
        v.posted = s.posted
    linear_workspace = linear_workspace or s.linear_workspace
    history = {}
    for h in s.history:
        if h.ts >= (history[h.name].ts if h.name in history else 0):
            history[h.name] = h
    watch_ts, watched = (s.watch.ts, s.watch.workers) if s.watch else (0.0, {})
    followed_prs = s.watch.prs if s.watch else {}
    review_requests = s.watch.review_requests if s.watch else []
    followed_stale = watch_ts if now - watch_ts > STALE_AFTER else 0.0
    owned = {p.owner: p for p in followed_prs.values() if p.owner}
    states = {}  # each live worker's state, as its row says it
    shown = set()
    retired = []
    retiring = waiting([a for a in s.actions if a.option == RETIRE and a.item.startswith("w-")])
    for w in s.workers:
        hook = s.hooks.get(w.name) or Hook()
        it = Item(id="w-" + w.name, name=w.name, title=w.title, repo=w.repo.rstrip("/").rsplit("/", 1)[-1] if w.repo else "",
                  agent="" if w.agent == "claude" else w.agent)
        if w.linear:
            it.ticket = w.linear.upper()
            if linear_workspace:
                it.ticket_url = f"https://linear.app/{linear_workspace}/issue/{it.ticket}"
        if w.state == "live":
            ww = watched.get(w.name)
            pr = ww.pr if ww else None
            stale = watch_ts if pr is not None and now - watch_ts > STALE_AFTER else 0.0
            if pr is not None and pr.fetched and now - pr.fetched > FETCH_STALE:
                stale = pr.fetched  # athena: the watch writes every loop, its GitHub fetch only every 2 minutes
            if pr is None:
                pr = pr_from_report(hook.report, hook.last_report)
            it.pr = pr_view(pr, stale)
            it.when = max(hook.ts, w.updated)
            it.actions = Actions(item=it.id, discuss=True, reply=True)
            it.raw_pr, it.branch = pr, w.branch
            if pr is not None:
                shown.add(pr_key(pr.url))
            state = "working" if hook.background and hook.state in ("idle", "idle-unreported") else hook.state  # its background work runs
            if state in ("", "unknown", "starting") and ww is not None and ww.state in ("blocked", "working", "idle", "done"):
                state = ww.state
            states[w.name] = state
            if w.no_pr and pr is None and not w.goal_pending and finished(state, hook):
                if it.id in retiring and now - retiring[it.id] < STUCK_AFTER:
                    continue  # Done is with athena, which retires it: gone from the page, as an answered item is
                place_finished(v, it, hook)
                if it.id in retiring:
                    it.sent = STUCK_WHY
                continue
            place_live(v, it, w, hook, state, pr)
        elif w.state == "retired":
            if now - w.updated > DONE_WINDOW:
                continue
            it.when = w.updated
            pr = history[w.name].pr if w.name in history else None
            if pr is None:
                pr = pr_from_report(hook.report, hook.last_report)
            f = owned.get(w.name)
            if f is not None and (pr is None or pr_key(pr.url) == pr_key(f.url)):
                shown.add(pr_key(f.url))
                if f.state == "OPEN" and f.move is not None:
                    it.pr = pr_view(f, followed_stale)
                    it.raw_pr, it.branch = f, w.branch
                    place_move(v, it, f.move)
                    continue
                pr = f
            if pr is None and not w.linear or now - w.updated > DONE_TODAY:
                continue
            it.pr = pr_view(pr, 0)
            it.icon, it.label = "retired", "retired"
            if pr is not None:
                if pr.state == "MERGED":
                    it.icon, it.label = "merged", "merged"
                elif pr.state == "CLOSED":
                    it.label = "closed unmerged"
            retired.append(it)
    for k in sorted(followed_prs):
        p = followed_prs[k]
        key = pr_key(p.url)
        if p.state != "OPEN" or p.move is None or key in shown or not key:
            continue
        shown.add(key)
        it = Item(id="pr-" + slug(k), name=repo_name(key), title=p.title, pr=pr_view(p, followed_stale), raw_pr=p)
        place_move(v, it, p.move)
    n = 0
    for r in review_requests:
        if not REPO_SLUG.match(r.repo) or r.number <= 0 or n >= REVIEW_REQUESTS_MAX:
            continue
        url = f"https://github.com/{r.repo}/pull/{r.number}"
        if pr_key(url) in shown:
            continue
        shown.add(pr_key(url))
        n += 1
        it = Item(id="rr-" + slug(f"{r.repo}-{r.number}"), name=repo_name(pr_key(url)), title=r.title, icon="done", badge=True,
                  label="your review requested", pr=PRView(url=url, text=f"#{r.number}"))
        if r.author:
            it.detail = "by " + r.author
        v.needs_you.append(it)
    v.done += retired
    place_awaiting(v, s, rechecks(s.actions), now)
    place_items(v, s, now)
    mark_sent(v, s.actions, now)
    split_flight(v, s, states, now)
    for it in v.needs_you:
        it.rank = need_rank(it, now)
    v.needs_you.sort(key=lambda it: (it.rank, it.due if it.rank == 0 else -it.when))
    for group in (v.ready, v.in_progress, v.working, v.waiting, v.done):
        group.sort(key=lambda it: -it.when)
    v.done = v.done[:DONE_MAX]
    v.health = health_view(s.health, now)
    v.title = f"({len(v.needs_you)}) athena" if v.needs_you else "athena"
    talk_on_every_need(v)
    v.actionable = {}
    for key, it in v.awaiting_prs.items():
        v.actionable[key] = it.actions
    for group in (v.needs_you, v.ready, v.in_progress, v.done):
        for it in group:
            if it.actions is not None:
                v.actionable[it.actions.item] = it.actions
    for key, acts in v.replies.items():
        v.actionable.setdefault(key, acts)  # one shown on a worker's row, or snoozed: its full view and its ticket still reply
    for it in v.needs_you + v.ready:  # a PR with a row of its own answers by that row's buttons, and by the send buttons an item
        c = it.carried                 # on it carries beside them (send_buttons), so a click on either is taken
        if c is None:
            continue
        have = v.actionable.get(c.item)
        if have is None:
            v.actionable[c.item] = c
            continue
        extra = [attr for attr in BUTTONS.values() if getattr(c, attr) and not getattr(have, attr)]
        if extra:
            have = replace(have)  # a copy: the PR's own row keeps its own buttons
            for attr in extra:
                setattr(have, attr, True)
            have.head = have.head or c.head
            v.actionable[c.item] = have
    return v


def talk_on_every_need(v: View):
    """Every Needs you row that is not an item's has Discuss and Reply, as a worker's row does: a PR's (whose answers are its PR's,
    pr:<key>, your review requested included) never leaves the human with nothing to say. An item's row has its own."""
    for it in v.needs_you:
        if it.id.startswith("ask-"):
            continue
        if it.actions is None and it.pr is not None and pr_key(it.pr.url):
            it.actions = Actions(item=PILL_ITEM + pr_key(it.pr.url), for_pr=True)
        if it.actions is not None:
            it.actions.discuss = it.actions.reply = True


def rechecks(actions) -> dict:
    return waiting([a for a in actions if a.option == "recheck"])


def waiting(actions) -> dict:
    """When each item's oldest still queued answer was given."""
    out = {}
    for a in actions:
        if a.status == "queued" and (a.item not in out or a.ts < out[a.item]):
            out[a.item] = a.ts
    return out


def need_rank(it: Item, now: float) -> int:
    """Due within a day first; then a blocked worker or failing checks; then the human's own calls; then PR rows."""
    if it.due > 0 and it.due - now < DONE_TODAY:
        return 0
    if it.icon in ("blocked", "fail"):
        return 1
    if it.id.startswith("ask-"):
        return 2
    return 3


def kind_label(a: Ask) -> str:
    if a.kind == "decision" and a.next == "you":
        return "your call"
    if a.kind == "result":
        return "result"
    if a.kind == "promise":
        return "athena promised"
    if a.kind == "incident":
        return "incident"
    return "your move" if a.next == "you" else f"{a.next}'s move"


def place_items(v: View, s: Snapshot, now: float):
    """Every open item where whose move it is says; an item on a live worker names that worker's row."""
    queued = waiting(s.actions)
    auto = {a.item: a for a in s.actions if a.auto and a.status == "queued"}
    rows = {}
    for group in (v.needs_you, v.awaiting, v.ready, v.in_progress, v.done):
        for it in group:
            rows[it.id] = it
    merged = merged_prs(s)
    prs = pr_index(s)
    pr_rows = {it.actions.item: it for it in v.needs_you + v.awaiting if it.actions is not None and it.actions.for_pr}
    # A PR whose own row the view holds back (stacked on an open PR, dismissed from Awaiting review) carries nothing either. One whose
    # row is In flight (its checks running, its worker on it) is not held: an item that asks the human to act on it carries its buttons.
    shown = {id(it) for it in v.awaiting}
    held = {pr_key(it.raw_pr.url) for it in v.needs_you + v.in_progress + v.awaiting_rows if it.raw_pr is not None and it.waits_on}
    held |= {pr_key(it.raw_pr.url) for it in v.awaiting_rows if it.raw_pr is not None and id(it) not in shown}  # dismissed
    held = {k for k in held if PILL_ITEM + k not in pr_rows}
    for a in s.asks:
        title, _ = a.title()
        it = Item(id="ask-" + a.id, name=a.name or "Untitled item", href="/item/" + a.id, call=inline(without_name(title, a.name)),
                  icon="note", label=kind_label(a), when=a.created, due=a.due, item=a.id, finds=[a.text, a.pr] + list(a.workers),
                  next=a.next, workers=list(a.workers))
        if a.pr:
            it.pr = PRView(url="https://github.com/" + a.pr.replace("#", "/pull/", 1), text=f"#{pr_number_of(a.pr)}")
        # Every open item takes a Reply, whatever its kind: it goes to HQ and never resolves the item by itself.
        acts = Actions(item=a.id, options=list(a.options), open=it.href, reply=True)
        it.actions = acts
        if not a.open():
            if now - a.resolved < DONE_TODAY:
                it.icon, it.label, it.when, it.due, it.actions = "ok", "resolved", a.resolved, 0.0, None
                if a.resolved_note:
                    it.label = a.resolved_note
                v.done.append(it)
            continue
        if a.kind != "decision":
            v.replies[a.id] = acts
        if a.snoozed(now):
            v.snoozed += 1
            continue
        if a.id in auto or a.applied is not None:
            label, verb = a.option(auto[a.id].option if a.id in auto else "").label, "athena is taking the rec on its own: "
            if a.applied is not None:
                label, verb = a.applied.label, "athena took the rec on its own: "
            it.icon, it.badge, it.label = "ready", True, verb + label
            acts.done, acts.undo = True, label
            it.need = a.need or f"nothing, unless you object: Undo takes back {label}, Done keeps it"
            v.ready.append(it)
            continue
        if a.id in queued and a.kind != "decision":
            it.sent = "sent to athena" if now - queued[a.id] < STUCK_AFTER else STUCK_WHY  # a reply leaves it on the page
        elif a.id in queued:
            if now - queued[a.id] < STUCK_AFTER:
                continue
            it.sent = STUCK_WHY
        if a.kind == "decision":
            acts.discuss = acts.reply = acts.hides = acts.rule = acts.snooze = True
            if a.rec:
                acts.take_rec = a.option(a.rec)
            else:
                acts.options_on_row = True  # no rec to take: its options themselves, when they are few enough
            if a.auto:
                it.auto_at = apply_at(a, s.last_seen, now)
            it.icon = "ask"
        elif a.kind == "result":
            acts.done = acts.snooze = True
            it.icon, it.badge = "done", True
        else:
            acts.done = True
            it.icon = {"request": "working", "promise": "idle", "incident": "fail"}.get(a.kind, "")
        if a.kind not in ("result", "decision") and a.pr and a.pr in merged:
            it.icon, it.badge, it.label = "merged", True, "merged: done when you have looked"
            acts.snooze = True
            it.need = a.need or "its PR merged: look at it, then mark it Done"
            v.ready.append(it)
            continue
        if a.kind != "decision" and a.next != "you":
            row = worker_row(rows, a.workers)
            if row is not None:
                if not row.title:
                    row.title = row.name
                row.name, row.href, row.item, row.next = it.name, it.href, a.id, a.next
                if row.pr is None and row.raw_pr is None:
                    row.item_pr = it.pr  # a worker with no PR yet links the item's, for display only
                row.finds += it.finds  # its ticket stays the ledger's `linear`: a worker's name is not a ticket
                continue
        if a.kind == "result" or a.next == "you":
            carry(it, a, prs, pr_rows, held, v)
        if a.kind == "result":
            v.ready.append(it)
        elif a.next == "you":
            v.needs_you.append(it)
        else:
            v.in_progress.append(it)


def link_tickets(v: View, idx):
    """Each row's line links every ticket it belongs to (tickets.mark's: its worker's --linear, its item's text or Linear link, its
    PR's title, its branch) to its Linear issue, where a workspace is known (tickets.Index's); one with none shows the id alone."""
    for group in (v.needs_you, v.ready, v.awaiting, v.in_progress, v.done):
        for it in group:
            own = {it.ticket: it.ticket_url} if it.ticket_url else {}
            it.links = [(t, (idx.tickets[t].url if t in idx.tickets else "") or own.get(t, "")) for t in it.tickets]


def pr_index(s: Snapshot) -> dict:
    """Every open PR the watch knows whose move it says, by key: a followed PR's own over a live worker's."""
    out = {}
    if s.watch:
        for ww in s.watch.workers.values():
            if ww.pr is not None and ww.pr.move is not None and ww.pr.state == "OPEN":
                out.setdefault(pr_key(ww.pr.url), ww.pr)
        for p in s.watch.prs.values():
            if p.move is not None and p.state == "OPEN":
                out[pr_key(p.url)] = p
    return out


def carry(it: Item, a: Ask, prs: dict, pr_rows: dict, held: set, v: View):
    """An item tied to a PR carries the buttons that PR's own row has (or would have, were it shown), never its Dismiss, Discuss or
    Reply: the item has its own. Beside them, whatever its kind and whoever's move the PR's state says it is, the send buttons the PR
    still lacks (send_buttons): an item is how athena asks the human to act on a PR that is not yet their move, so its ask always has
    its button (a156: approved by a teammate, not posted, auto-merge off, checks running). Its need line is its own need, else what
    the PR's state asks, else a decision's options, else that athena never said. A decision carries them beside its own options, so
    the human can send or merge the PR without going through Take rec. A PR whose row the view holds back carries nothing."""
    key = a.pr.lower() if a.pr else ""
    p = prs.get(key)
    if key:
        found = pr_rows.get(PILL_ITEM + key)
        if found is not None:
            c = replace(found.actions)
            p = found.raw_pr if found.raw_pr is not None and found.raw_pr.move is not None else p
        elif p is not None and key not in held:
            c = pr_actions(Item(raw_pr=p), p.move, v.open_prs, v.posted)
        else:
            c = None
        if c is not None and p is not None:
            send_buttons(c, p, v.open_prs, v.posted)
        if c is not None:
            c.dismiss = c.discuss = c.reply = False
            if c.on_row():
                it.carried = c
    pr_line = pr_need(p.move, it.carried) if it.carried is not None and p is not None else ""
    it.need = a.need
    if not it.need and a.kind == "decision" and a.options:
        it.need = "Your call: " + either([o.label for o in a.options])  # its own call first; its PR's buttons beside
    it.need = it.need or pr_line
    if not it.need and a.kind == "result" and a.next != "you":
        it.need = "read it, then mark it Done"  # a result is for the human to read, whoever moves next
    it.need = it.need or NEED_UNSTATED


def either(words) -> str:
    return " or ".join(words) if len(words) < 3 else ", ".join(words[:-1]) + " or " + words[-1]


def pr_need(m, c: Actions) -> str:
    """What a PR's state asks of the human, by the buttons it offers: "Approved and green: click Auto-merge or Merge"."""
    lead = PR_NEED.get(m.kind) or m.label
    buttons = [label for on, label in ((c.auto_merge, "Auto-merge"), (c.go, "Merge"), (c.review_post, "Review + post"),
                                       (c.request_review, "Request reviewers"), (c.recheck, "Re-check")) if on]
    if buttons:
        return f"{lead}: click {either(buttons)}"
    return f"{lead}: open the PR" if c.open_pr else lead


def without_name(title: str, name: str) -> str:
    """The title less the name it starts with (any case) and the stop after it, so the row says the name once."""
    if not name or len(title) < len(name) or title[:len(name)].lower() != name.lower():
        return title
    rest = title[len(name):]
    if rest and (unicodedata.category(rest[0])[0] in "LN"):
        return title
    return rest.lstrip(" :,;·—–-")


def worker_row(rows, workers):
    for w in workers:
        if "w-" + w in rows:
            return rows["w-" + w]
    return None


def merged_prs(s: Snapshot) -> set:
    out = set()
    if s.watch:
        for ww in s.watch.workers.values():
            if ww.pr is not None and ww.pr.state == "MERGED":
                out.add(pr_key(ww.pr.url))
        for p in s.watch.prs.values():
            if p.state == "MERGED":
                out.add(pr_key(p.url))
    for h in s.history:
        if h.pr is not None and h.pr.state == "MERGED":
            out.add(pr_key(h.pr.url))
    return out


def repo_name(key: str) -> str:
    repo = key.split("#", 1)[0]
    return repo.split("/", 1)[1] if "/" in repo else ""


MOVE_OVER_WORKING = {"approved", "queued", "changes"}
MOVE_MERGES = {"approved", "mergeable", "reviewing"}


def place_move(v: View, it: Item, m):
    """A PR's row where whose move it is says: Needs you when it is the human's, the Awaiting review row, else In flight."""
    it.label, it.badge, it.moved = m.label, m.needs, True
    it.icon = {"approved": "ready", "mergeable": "ready", "queued": "ok", "reviewing": "review", "failing": "fail", "pending": "working",
               "unrequested": "done"}.get(m.kind, "pr")
    if m.kind == "changes":
        it.icon = "done" if m.needs else "working"
    if it.pr is not None:
        it.pr.review = ""
        if m.kind in ("failing", "pending"):
            it.pr.checks = ""
    key = pr_key(it.raw_pr.url) if it.raw_pr is not None else ""
    if v.open_prs and key and m.kind in ("awaiting", "unrequested"):
        # Where #open-prs is set, a PR waits on a teammate only once it was fully sent: reviewers requested AND posted. Until then it
        # is the human's move, whatever half HQ or anyone did; the page reads open-prs-posted.json itself, so a post shows at once.
        if sent(v, it.raw_pr):
            if m.kind != "awaiting":  # sent since the watch last looked: the page reads the post itself
                it.label = "awaiting review · " + ", ".join(it.raw_pr.requested)
                it.raw_pr = replace(it.raw_pr, move=replace(m, label=it.label, kind="awaiting", needs=False))
            v.awaiting_rows.append(it)
            return
        m = replace(m, label=UNSENT, kind="unrequested", needs=True)
        it.label, it.badge, it.icon = m.label, True, "done"
        it.raw_pr = replace(it.raw_pr, move=m)  # an item with --pr reads its need line from this row's move
    if m.kind == "awaiting" and m.label == "posted in #open-prs":
        it.posted = True  # athena's prs.move says so itself, where no channel is set
    if m.kind == "awaiting" and key:
        v.awaiting_rows.append(it)
        return
    if m.needs:
        if key:
            it.actions = pr_actions(it, m, v.open_prs, v.posted)
        v.needs_you.append(it)
    else:
        v.in_progress.append(it)


def can_auto_merge(p, m) -> bool:
    """Auto-merge is offered where athena merges on the human's word, while GitHub shows it off, at a head the answer can name."""
    return m is not None and m.athena_merges and not p.auto_merge and p.head != ""


def sent(v: View, p) -> bool:
    """Whether a PR was fully sent for review where #open-prs is set: a reviewer requested and the PR in open-prs-posted.json."""
    return bool(p.requested) and pr_key(p.url) in (v.posted or {})


def pr_actions(it: Item, m, open_prs: bool, posted=None) -> Actions:
    """A Needs you PR row's buttons, by why it needs the human."""
    key = pr_key(it.raw_pr.url)
    a = Actions(item=PILL_ITEM + key, discuss=True, for_pr=True)
    if m.kind == "unrequested":  # the human sends it: Review + post, Auto-merge, or both, in either order
        # Only the half still missing: Review + post until it is posted (HQ requests reviewers only if none are), Request reviewers
        # once it is posted with none requested. It promises a post only where there is a channel to post in.
        done_post = open_prs and key in (posted or {})
        a.review_post = open_prs and not done_post
        a.request_review = not open_prs or done_post and not it.raw_pr.requested
        a.auto_merge, a.head = can_auto_merge(it.raw_pr, m), it.raw_pr.head
    elif m.kind == "failing":
        a.recheck = True
    elif m.kind in ("approved", "mergeable"):
        a.open_pr, a.num = it.raw_pr.url, f"#{pr_number_of(key)}"
        a.go, a.head = m.athena_merges and it.raw_pr.head != "", it.raw_pr.head
        a.auto_merge = can_auto_merge(it.raw_pr, m)  # ready either way GitHub reads it: approved, or no review rule to wait on
    elif m.kind == "changes":
        a.open_pr, a.num = it.raw_pr.url, f"#{pr_number_of(key)}"
    else:
        a.for_pr, a.reply = False, True
    return a


# A PR in one of these moves has nothing to send: its checks fail or changes were asked (fix it first), it is a draft, its live
# worker has not reported DONE or HQ's review has not passed (athena's gate), it is already set to merge (in a queue or auto-merge
# on), or done.
SEND_NEVER = {"failing", "changes", "queued", "draft", "working", "reviewing", "merged", "closed"}


def send_buttons(a: Actions, p: PR, open_prs: bool, posted=None):
    """The send buttons an item on PR p carries by the PR's own state, beside its row's: Review + post while it is not posted in
    #open-prs (where a channel is set), Request reviewers while it needs a review and nobody is asked (once posted, or with no channel),
    and Auto-merge while it is off where athena merges. Merge and Re-check stay its row's, as its move says: the merge rules hold."""
    m = p.move
    if m is None or m.gated or p.state != "OPEN" or p.draft or p.queued or m.kind in SEND_NEVER or p.checks == "failure" or \
            p.review == "CHANGES_REQUESTED":
        return
    done_post = pr_key(p.url) in (posted or {})
    if open_prs and not done_post:
        a.review_post = True
    elif not p.requested and p.review == "REVIEW_REQUIRED" and (done_post or not open_prs and m.kind != "awaiting"):
        a.request_review = True  # with no channel, an awaiting move with nobody asked was posted already (prs.move)
    if can_auto_merge(p, m):
        a.auto_merge, a.head = True, p.head
    if a.review_post or a.request_review or a.auto_merge:
        a.for_pr = True


# A PR button by the name an item's need would give it, and its Actions attribute. "Merge" is the word alone, never Auto-merge's.
BUTTON_ATTRS = {"Review + post": "review_post", "Request reviewers": "request_review", "Auto-merge": "auto_merge", "Merge": "go",
                "Re-check": "recheck"}
_NAMED = re.compile(r"Review \+ post|Request reviewers|Auto-merge|Re-check|(?<![\w-])Merge\b")
_SENTENCE_START = re.compile(r"(^|[.!?:;]\s+)$")


def buttons_named(text: str) -> List[str]:
    """The PR buttons a need names, as the dash labels them, each once. Case is kept, and a Merge that starts a sentence is the verb,
    not the button: "Merge it on GitHub", "Approved: Merge it on GitHub" and "merge when green" name none, "Approved: click Merge"
    does."""
    text = text or ""
    return list(dict.fromkeys(m.group(0) for m in _NAMED.finditer(text)
                              if m.group(0) != "Merge" or not _SENTENCE_START.search(text[:m.start()])))


def unoffered(s: Snapshot, a: Ask, now: float) -> List[Tuple[str, str]]:
    """Each PR button a's need names that its row would not show, with why, as the dash would build the page with a in it. Nothing
    when its row shows no need line (In flight), and nothing for a button that is one of its own options."""
    named = [b for b in buttons_named(a.need) if b not in {o.label for o in a.options}]
    if not named or not a.pr:
        return []
    v = build(replace(s, asks=[x for x in s.asks if x.id != a.id] + [a], actions=[]), now)
    row = next((it for it in v.needs_you + v.ready if it.id == "ask-" + a.id), None)
    if row is None:
        return []
    c = row.carried
    key = a.pr.lower()
    p = pr_index(s).get(key)
    held = held_why(v, key) if p is not None else ended_why(s, key)
    return [(b, held or why_no_button(b, key, p, v.open_prs, v.posted)) for b in named
            if c is None or not getattr(c, BUTTON_ATTRS[b])]


def held_why(v: View, key: str) -> str:
    """Why the view holds PR key's row back, so an item on it carries nothing (place_items' held): stacked on an open PR, or
    dismissed from Awaiting review. "" when it has a row whose buttons an item carries."""
    if any(it.actions is not None and it.actions.item == PILL_ITEM + key and it.actions.for_pr for it in v.needs_you + v.awaiting):
        return ""
    shown, rows = {id(it) for it in v.awaiting}, {id(it) for it in v.awaiting_rows}
    for it in v.needs_you + v.in_progress + v.awaiting_rows:
        if it.raw_pr is None or pr_key(it.raw_pr.url) != key:
            continue
        if it.waits_on:
            return f"it is stacked on {it.waits_on}, still open: an item on it carries none of its buttons until that merges"
        if id(it) in rows and id(it) not in shown:
            return "it was dismissed from Awaiting review: an item on it carries none of its buttons until its state changes"
    return ""


def ended_why(s: Snapshot, key: str) -> str:
    """A PR the watch last saw merged or closed, said so; "" for one it does not know."""
    if key in merged_prs(s):
        return f"{key} is merged"
    if key in closed_prs(s):
        return f"{key} is closed"
    return ""


def why_no_button(label: str, key: str, p, open_prs: bool, posted) -> str:
    """Why PR key's row offers no button label, in the words athena's refusal gives HQ."""
    if p is None or p.move is None:
        return (f"athena does not follow {key} (no live or retired worker's PR, nor one in a stack), so the dash has no state of it to "
                "offer buttons from")
    m = p.move
    if label in ("Auto-merge", "Merge") and not m.athena_merges:
        return f"a human merges in {key.split('#', 1)[0]}: its row has no Auto-merge or Merge, only Open PR"
    if p.state != "OPEN" or m.kind in ("merged", "closed"):
        return f"{key} is {(p.state or m.kind).lower()}"
    if p.draft or m.kind == "draft":
        return f"{key} is a draft"
    if m.gated or m.kind in ("working", "reviewing"):
        return ("athena's gate holds it: its worker has not reported DONE, or HQ's review has not passed at its head. Ask once both "
                "have")
    if label == "Re-check":
        return f"Re-check shows only while its checks fail; now: {m.label}"
    if label == "Merge":
        return f"Merge shows only once it is approved (or needs no review) and its checks are green; now: {m.label}"
    if p.checks == "failure" or m.kind == "failing":
        return "its checks are failing: Re-check is its button"
    if p.review == "CHANGES_REQUESTED" or m.kind == "changes":
        return "changes were requested: there is nothing to send until they are made"
    if p.queued or m.kind == "queued":
        return f"it is set to merge already: {m.label}"
    if label == "Auto-merge":
        return "auto-merge is on already" if p.auto_merge else "the watch has no head for it yet"
    done_post = key in (posted or {})
    if label == "Review + post":
        if not open_prs:
            return "no #open-prs channel is set: its button is Request reviewers"
        return "it is posted in #open-prs already" + ("" if p.requested else ": its button is Request reviewers")
    if p.requested:
        return "reviewers are requested already: " + ", ".join(p.requested)
    if p.review == "APPROVED":
        return "it is approved already"
    if p.review != "REVIEW_REQUIRED":
        return "it needs no review"
    if open_prs and not done_post:
        return "it is not posted in #open-prs yet: its button is Review + post, which requests the reviewers too"
    return f"its state now: {m.label}"


def clashes(a: str, b: str) -> bool:
    """Whether a PR's button answer b waits while a is queued for it. Review + post, Auto-merge and Re-check each wait only on
    themselves, so a click on one leaves the others offered; a Merge go (or an answer from before Review + post) holds them all."""
    return bool(SENT_TEXT.get(a) and SENT_TEXT.get(b)) and (SAME.get(a, a) == SAME.get(b, b) or a in HOLDS or b in HOLDS)


BUTTONS = {"review-post": "review_post", "request-review": "request_review", "auto-merge": "auto_merge", "recheck": "recheck", "go": "go"}


def mark_sent(v: View, actions, now: float):
    """A PR row whose button answer athena has queued says so, and offers that answer, and any that waits on it, again only once done,
    undone or stuck. An Awaiting review row keeps its Auto-merge until one is queued, and its Re-check until a re-check is."""
    sent = {}
    for a in actions:
        if a.status == "queued" and now - a.ts < STUCK_AFTER and SENT_TEXT.get(a.option):
            sent.setdefault(a.item, []).append(a.option)
    for it in v.needs_you:
        a = it.actions
        if a is not None and a.for_pr and sent.get(a.item):
            it.sent = ", ".join(dict.fromkeys(SENT_TEXT[o] for o in sent[a.item]))
            for option, attr in BUTTONS.items():
                if any(clashes(q, option) for q in sent[a.item]):
                    setattr(a, attr, False)
    for it in v.needs_you + v.ready:
        a = it.carried
        if a is not None and sent.get(a.item):
            it.sent = ", ".join(t for t in [it.sent] + list(dict.fromkeys(SENT_TEXT[o] for o in sent[a.item])) if t)
            for option, attr in BUTTONS.items():
                if any(clashes(q, option) for q in sent[a.item]):
                    setattr(a, attr, False)
    for it in v.awaiting:
        queued = sent.get(it.actions.item, [])
        for option, attr in (("auto-merge", "auto_merge"), ("recheck", "recheck")):
            if getattr(it.actions, attr) and any(clashes(q, option) and q != "recheck" for q in queued):
                setattr(it.actions, attr, False)  # a queued re-check says so already (place_awaiting)
        if "auto-merge" in queued:
            it.sent = ", ".join(t for t in (it.sent, SENT_TEXT["auto-merge"]) if t)


def place_live(v: View, it: Item, w, hook: Hook, state: str, pr):
    report = hook.report
    text = summary(hook)
    if w.goal_pending:
        it.icon, it.badge, it.label = "blocked", True, "waiting at a startup prompt"
        it.detail = "Answer it in its Rex session; athena then sends the goal."
        v.needs_you.append(it)
    elif state == "blocked":
        it.icon, it.badge = "blocked", True
        it.label, it.detail = "permission prompt", text
        if report is not None and report.status in ("BLOCKED", "NEEDS_CONTEXT"):
            it.label = {"BLOCKED": "blocked", "NEEDS_CONTEXT": "needs context"}[report.status]
            if report.concerns:
                it.detail = one_line(report.concerns[0])
        v.needs_you.append(it)
    elif pr is not None and pr.state == "MERGED":
        it.icon, it.label = "merged", "merged, not retired yet"
        v.done.append(it)
    elif pr is not None and pr.state == "OPEN" and not pr.draft and pr.move is not None and \
            (state != "working" or pr.move.kind in MOVE_OVER_WORKING) and (pr.move.kind not in MOVE_MERGES or reported(state, hook)):
        it.detail = text
        place_move(v, it, pr.move)
    else:
        it.icon, it.label, it.detail = state_icon(state, pr), state_label(state, report), text
        if state == "working" and hook.background and hook.state != "working":
            it.label = "working (background)"
        if not it.detail and report is not None and report.concerns:
            it.detail = one_line(report.concerns[0])
        if pr is not None and pr.checks == "failure":
            it.icon = "fail"
        v.in_progress.append(it)


def finished(state: str, h: Hook) -> bool:
    """Its last report is DONE or DONE_WITH_CONCERNS and it has not started on anything since, its Claude still there or not. The
    gate giving way after it (idle-unreported) is not finished: that turn ended without a report it took."""
    return state != "idle-unreported" and reported(state, h)


def place_finished(v: View, it: Item, hook: Hook):
    """A worker spawned with --no-pr that reported DONE: its work is complete without a PR by design, so it is Ready for you, never
    Needs you. Done on its row queues RETIRE for its worker; HQ merges its branch if need be and retires it."""
    r = hook.report or hook.last_report
    it.icon, it.badge = "ready", True
    it.label = "done with concerns, no PR" if r is not None and r.status == "DONE_WITH_CONCERNS" else "done, no PR"
    it.detail = summary(hook)
    if not it.detail and r is not None and r.concerns:
        it.detail = one_line(r.concerns[0])
    it.need = FINISHED_NEED
    it.actions.options = [Option(id=RETIRE, label="Done", icon="check", do=RETIRE)]
    v.ready.append(it)


def reported(state: str, h: Hook) -> bool:
    if state == "done":
        return True
    r = h.report or h.last_report
    return state in ("idle", "idle-unreported", "exited") and r is not None and r.status in ("DONE", "DONE_WITH_CONCERNS")


def state_icon(state: str, pr) -> str:
    if state == "done":
        return "review"
    if state == "working":
        return "working"
    if state == "exited":
        return "exited"
    if state == "limit":
        return "idle"
    return "pr" if pr is not None else "idle"


def state_label(state: str, r) -> str:
    if state == "done":
        return "done with concerns, athena reviewing" if r is not None and r.status == "DONE_WITH_CONCERNS" else "done, athena reviewing"
    return {"working": "working", "idle": "idle", "idle-unreported": "stopped without a report", "exited": "its Claude exited",
            "limit": "parked at a usage limit", "": "starting", "unknown": "starting", "starting": "starting"}.get(state, state)


_PR_NUMBER = re.compile(r"/pull/(\d+)")


def pr_from_report(*reports) -> Optional[PR]:
    for r in reports:
        if r is not None and r.pr.startswith("https://"):
            m = _PR_NUMBER.search(r.pr)
            return PR(url=r.pr, number=int(m.group(1)) if m else 0)
    return None


def pr_view(pr, stale: float) -> Optional[PRView]:
    if pr is None:
        return None
    pv = PRView(url=pr.url, text="PR", checks=pr.checks, stale_since=stale)
    if pr.number > 0:
        pv.text = f"#{pr.number}"
    if pr.draft:
        pv.text += " draft"
    pv.review = {"APPROVED": "approved", "CHANGES_REQUESTED": "changes requested"}.get(pr.review, "")
    if pr.checks == "none":
        pv.checks = ""
    return pv


_REPORT_TAIL = re.compile(r'"\s*[,:]\s*["\[{]|"\]?\s*}\s*$')


def summary(h: Hook) -> str:
    """The worker's last line of prose: never its ATHENA-REPORT, not even a cut-off tail of one."""
    s = h.summary
    i = s.rfind("ATHENA-REPORT")
    if i >= 0:
        s = s[:i]
    elif (h.report is not None or h.last_report is not None) and _REPORT_TAIL.search(s):
        return ""
    return last_line(s)


def one_line(s: str) -> str:
    s = " ".join(s.split())
    return s[:REPORT_ITEM_MAX - 1].rstrip(" ") + "…" if len(s) > REPORT_ITEM_MAX else s


def last_line(s: str) -> str:
    for line in reversed(s.strip().split("\n")):
        t = line.strip()
        if t and not t.startswith("ATHENA-REPORT"):
            return t
    return ""


_NON_SLUG = re.compile(r"[^a-z0-9]+")


def slug(s: str) -> str:
    return _NON_SLUG.sub("-", s.lower()).strip("-")[:32]


_STRONG = re.compile(r"\*\*([^*]+)\*\*")
_CODE = re.compile(r"`([^`]+)`")


def _esc(s: str) -> str:
    """As Go's template.HTMLEscapeString."""
    return s.replace("&", "&amp;").replace("'", "&#39;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&#34;").replace("\x00", "�")


def _prose(s: str) -> str:
    out = _esc(s)
    out = _STRONG.sub(r"<strong>\1</strong>", out)
    return _CODE.sub(r'<span class="code">\1</span>', out)


def inline(s: str, own: str = "") -> str:
    """The little markdown a row's line uses: links, bare URLs, **bold** and `code`; escaped first. Under the row of PR `own`, a bare
    URL of that PR is dropped, and any other bare PR URL shows as its short owner/name#n."""
    b = []
    last = 0
    for m in LINKS.finditer(s):
        b.append(_prose(s[last:m.start()]))
        last = m.end()
        text = url = m.group(0)
        if m.group(1) is not None:
            text, url = m.group(1), m.group(2)
        else:
            key = pr_key(url)
            if key:
                if key == own:
                    if "".join(b).endswith(" ") and s[last:].startswith(" "):
                        last += 1
                    continue
                sm = PR_KEY_URL.match(url)
                text, url = f"{sm.group(1)}#{sm.group(2)}", sm.group(0)
        b.append(f'<a href="{_esc(url)}">{_esc(text)}</a>')
    b.append(_prose(s[last:]))
    return "".join(b).rstrip(" :;,-–—")


def place_awaiting(v: View, s: Snapshot, queued, now: float):
    """Awaiting review: a full row per PR waiting on a teammate's review, with its status split, in stack order; a PR stacked on
    another open one says which it waits on, on its own row. A PR whose registered prerequisite (the PR before it in a stack.json
    chain) is still open is never the human's move: from Needs you it goes to In flight, saying what it waits on."""
    def hidden(it):
        d = s.dismissed.get(pr_key(it.raw_pr.url))
        return d is not None and d.head == it.raw_pr.head and d.review == it.label
    nodes = {}  # every open PR with a row, by key: a dismissed one too, which is still open
    for it in v.awaiting_rows + v.needs_you + v.in_progress:
        k = pr_key(it.raw_pr.url) if it.raw_pr is not None and it.raw_pr.state not in ("MERGED", "CLOSED") else ""
        if k and k not in nodes:
            nodes[k] = it
    ended = merged_prs(s) | closed_prs(s)
    registered, rank = {}, {}
    for c in s.stacks:
        for i, n in enumerate(c.prs):
            k = f"{c.repo}#{n}"
            rank[k] = i
            if i > 0:
                registered[k] = f"{c.repo}#{c.prs[i - 1]}"
    parent = dict(registered)
    heads = {}
    for k, it in nodes.items():
        b = it.raw_pr.branch or it.branch
        if b:
            heads[repo_of(k) + "|" + b] = k
    for k, it in nodes.items():
        if k not in parent and it.raw_pr.base:
            p = heads.get(repo_of(k) + "|" + it.raw_pr.base)
            if p and p != k:
                parent[k] = p

    def is_open(k):
        """A PR with a row is open; a registered one without a row is too, unless GitHub said it merged or closed."""
        return k in nodes or k not in ended
    path = {}

    def path_of(k, seen):
        """k's chain from its stack's root down to k. A link to a PR no longer open is dropped, and so is the one that closes a
        cycle (bad data), the same way every time."""
        if k in path:
            return path[k]
        p = parent.get(k)
        if p and (p in seen or p == k or not is_open(p)):
            parent.pop(k)
            p = None
        path[k] = (path_of(p, seen | {k}) if p else []) + [k]
        return path[k]
    for k in sorted(nodes):
        path_of(k, set())

    def waits_on(k):
        return f"#{pr_number_of(parent[k])}" if k in parent else ""

    rows = [it for it in v.awaiting_rows if not hidden(it)]
    for it in rows:
        k = pr_key(it.raw_pr.url)
        it.waits_on = waits_on(k)
        it.icon, it.badge = "pr", False
        if it.pr is not None:
            it.pr.checks = ""  # the split says it
        it.split = status_split(it.raw_pr, k, v.posted)
        it.when = it.when or float((v.posted or {}).get(k) or 0) or it.raw_pr.created
        it.actions = Actions(item=PILL_ITEM + k, recheck=True, dismiss=True, for_pr=True, head=it.raw_pr.head)
        it.actions.auto_merge = can_auto_merge(it.raw_pr, it.raw_pr.move)  # sent for review, not yet set to merge itself
        ts = queued.get(it.actions.item)
        if ts is not None and now - ts < STUCK_AFTER:
            it.sent, it.actions.recheck = SENT_TEXT["recheck"], False

    def order(it):
        """By repo, newest stack first, then down its chain: stack.json's order, else the PR number. A stack's place is its first
        PR with a row: one not followed yet never outranks the newest first."""
        k = pr_key(it.raw_pr.url)
        p = [x for x in path[k] if x in nodes]
        return repo_of(k), -pr_number_of(p[0]), [(rank.get(x, len(rank)), pr_number_of(x)) for x in p[1:]]
    v.awaiting = sorted(rows, key=order)
    v.awaiting_prs = {it.actions.item: it for it in v.awaiting}
    live = {"w-" + w.name for w in s.workers if w.state == "live"}
    for it in list(v.needs_you):
        k = pr_key(it.raw_pr.url) if it.moved and it.raw_pr is not None else ""
        if k and k in parent and parent[k] == registered.get(k):
            it.icon, it.badge = "pr", False
            it.actions = Actions(item=it.id, discuss=True, reply=True) if it.id in live else None  # as In flight's live worker rows
            v.needs_you.remove(it)
            v.in_progress.append(it)
    for it in v.needs_you + v.in_progress:
        if it.raw_pr is not None and pr_key(it.raw_pr.url) in nodes:
            it.waits_on = waits_on(pr_key(it.raw_pr.url))


def status_split(p: PR, key: str, posted) -> List[Part]:
    """Where an awaiting PR stands in sending and merging: reviewers requested, posted in #open-prs (where a channel is set),
    auto-merge, the merge queue, approvals and changes requested, and checks."""
    parts = [Part("ok", "reviewers " + ", ".join(p.requested)) if p.requested else Part("wait", "no reviewer requested")]
    if posted is not None:
        parts.append(Part("ok", "posted in #open-prs") if key in posted else Part("wait", "not posted in #open-prs"))
    parts.append(Part("ok", "auto-merge on") if p.auto_merge else Part("wait", "auto-merge off"))
    parts.append(Part("ok", "in merge queue") if p.queued else Part("wait", "not in merge queue"))
    approvals = sum(1 for st in p.reviews.values() if st == "APPROVED")
    parts.append(Part("ok", f"{approvals} approval{'s' if approvals > 1 else ''}") if approvals else Part("wait", "no approvals"))
    changes = sorted(who for who, st in p.reviews.items() if st == "CHANGES_REQUESTED")
    if changes:
        parts.append(Part("bad", "changes requested by " + ", ".join(changes)))
    checks = {"success": Part("ok", "checks green"), "failure": Part("bad", "checks failing"), "pending": Part("wait", "checks running")}
    if p.checks in checks:
        parts.append(checks[p.checks])
    return parts


def closed_prs(s: Snapshot) -> set:
    """PRs GitHub last said were closed unmerged."""
    out = set()
    if s.watch:
        for p in [ww.pr for ww in s.watch.workers.values()] + list(s.watch.prs.values()):
            if p is not None and p.state == "CLOSED":
                out.add(pr_key(p.url))
    return out


WAIT_IDLE = "a worker, idle"
# What a Waiting item waits on, by its next. A worker's is its worker's state (wait_reason).
WAITS_ON_NEXT = {"athena": "athena", "colleague": "a colleague", "customer": "a customer", "reviewer": "a teammate's review", "ci": "CI"}
WAITS_ON_STATE = {"done": "athena", "limit": "a usage limit", "": "a worker, starting", "unknown": "a worker, starting",
                  "starting": "a worker, starting"}


def split_flight(v: View, s: Snapshot, states: Dict[str, str], now: float):
    """In flight as the page shows it: Working, a row a live worker runs right now (its own, or an item's on it), and Waiting,
    every other row, each saying what it waits on."""
    snoozed = [a for a in s.asks if a.kind == "decision" and a.next == "you" and a.open() and a.snoozed(now)]
    prs = {}
    if s.watch:
        for p in [ww.pr for ww in s.watch.workers.values()] + list(s.watch.prs.values()):
            if p is not None and pr_key(p.url):
                prs.setdefault(pr_key(p.url), p)
    v.working, v.waiting = [], []
    for it in v.in_progress:
        workers = row_workers(it)
        if any(states.get(w) == "working" for w in workers):
            v.working.append(it)
            continue
        it.reason, it.nudge = wait_reason(it, workers, states, snoozed, prs, now, v)
        if it.label == "working" and it.id[2:] in states:  # its PR's move says so until it reports: the worker's own state does
            it.label = state_label(states[it.id[2:]], None)
        v.waiting.append(it)


def row_workers(it: Item) -> List[str]:
    """The workers a row stands for: a worker row's own, and an item's."""
    own = [it.id[2:]] if it.id.startswith("w-") else []
    return own + [w for w in it.workers if w not in own]


def wait_reason(it: Item, workers, states, snoozed, prs, now: float, v: View):
    """(what a Waiting row waits on, whether HQ owes a worker a nudge), from what athena knows, first match first: a decision of the
    human's it is tied to and they snoozed, its registered prerequisite, its PR, its item's next, its worker's state."""
    key = pr_key(it.raw_pr.url) if it.raw_pr is not None else pr_key(it.pr.url) if it.pr is not None else ""
    for d in snoozed:
        if key and d.pr.lower() == key or set(d.workers) & set(workers):
            from athena.caps.dash.page import at
            return "a decision of yours, snoozed until " + at(unix_local(d.snooze_until), unix_local(now)), False
    if it.waits_on:
        return it.waits_on + " merging", False
    p = it.raw_pr or prs.get(key)
    if p is not None and p.state == "OPEN":
        kind = p.move.kind if p.move is not None else ""
        approved = p.review == "APPROVED"
        if kind == "queued" or p.queued or p.auto_merge and approved:
            return "the merge queue", False
        if kind == "pending" or p.checks == "pending":
            return "CI", False
        if (kind == "awaiting" or p.requested and not p.draft and not approved) and (not v.open_prs or sent(v, p)):
            return "a teammate's review", False  # where #open-prs is set, only once it was fully sent
        if kind == "reviewing":
            return "athena", False
    if it.next in WAITS_ON_NEXT:
        return WAITS_ON_NEXT[it.next], False
    live = [w for w in workers if w in states]
    if it.next == "worker" or live:
        state = states.get(live[0], "") if live else "exited"
        if state in WAITS_ON_STATE:
            return WAITS_ON_STATE[state], False
        return WAIT_IDLE, True  # idle, stopped without a report, exited, or no longer live
    return "its author", False


def repo_of(key: str) -> str:
    return key.split("#", 1)[0]


def pr_number_of(key: str) -> int:
    try:
        return int(key.split("#", 1)[1])
    except (IndexError, ValueError):
        return 0


def health_view(h, now: float) -> HealthView:
    """The page's one dot: never green without a fresh check, and grey saying why."""
    if h is None:
        return HealthView("unknown", "doctor hasn't reported", "athena doctor has not reported yet (no health.json). " + DOCTOR_FIX)
    if h.ts - now > 60:  # athena: a check from the future is a clock that moved back, never ok
        return HealthView("unknown", "the clock moved back since doctor's last check",
                          "health.json is dated after now: the clock moved back since doctor wrote it. " + DOCTOR_FIX)
    if now - h.ts > HEALTH_STALE:
        at, today = unix_local(h.ts), unix_local(now)
        last = at.strftime("%H:%M") if at.date() == today.date() else at.strftime("%a %H:%M")
        return HealthView("unknown", "doctor not running · last check " + last,
                          "athena doctor last checked at " + at.strftime("%a %H:%M") + " and should check every minute. " + DOCTOR_FIX)
    if h.ok:
        return HealthView("ok", "all ok", "athena doctor's last check: " + unix_local(h.ts).strftime("%H:%M"))
    lines = []
    for p in h.problems:
        line = (p.check + ": " + p.detail).strip() if p.detail else p.check
        lines.append(line[2:] if line.startswith(": ") else line)
    text = "something is wrong"
    if lines:
        text = clip(lines[0], 60)
        if len(lines) > 1:
            text += f" · +{len(lines) - 1} more"
    return HealthView("bad", text, "\n".join(lines))


def apply_at(a: Ask, last_seen: float, now: float) -> float:
    """When a default applies: DEFAULT_AFTER after filing, or, while the human has been away, AWAY_AFTER after the later of its
    filing and their last activity."""
    at = a.created + DEFAULT_AFTER
    if last_seen > 0 and now - last_seen >= AWAY_AFTER:
        at = min(at, max(a.created, last_seen) + AWAY_AFTER)
    return at


def due_defaults(s: Snapshot, now: float) -> list:
    """Items whose default applies now: never one with a stake, snoozed, applied, or with an answer queued or taken."""
    answered = {a.item for a in s.actions if a.status != "cancelled"}
    return [a for a in s.asks if a.auto and not a.stakes and a.kind == "decision" and a.offers(a.rec) and a.open() and
            not a.snoozed(now) and a.applied is None and a.id not in answered and now >= apply_at(a, s.last_seen, now)]


def timeline(a: Ask, actions) -> list:
    """An item's log and the answers given on it, oldest first."""
    from athena.caps.dash.state import LogEntry
    out = list(a.log)
    for act in actions:
        if act.item != a.id:
            continue
        if act.auto:
            what = "athena took the rec on its own: " + a.option(act.option).label
        elif act.discuss:
            what = "you asked to discuss it in HQ"
        elif act.text:
            what = "you replied: " + clip(act.text, 160)
        elif act.option == UNDO_DEFAULT:
            what = "you undid the default"
        else:
            what = "you answered: " + a.option(act.option).label
        if act.rule:
            what += " (and don't ask again)"
        if act.status == "cancelled":
            what += " (undone)"
        elif act.status == "queued":
            what += " (athena has it queued)"
        out.append(LogEntry(ts=act.ts, text=what))
    out.sort(key=lambda e: e.ts)
    return out


def now() -> float:
    return time.time()
