"""The Tickets view: each Linear ticket athena tracks, with its PRs and its branches that have no PR yet, and which of the main
screen's rows belong to it. Pure over the snapshot, the built view and the time: no Linear or GitHub call, only what athena
already records (the ledger's --linear, --title and branch, watch.json and run/follow.json's PRs, history.jsonl, stack.json and
needs-you.json's items).

A ticket is a Linear id such as PLT-1234. It comes from, in order of trust:
- a worker's ledger --linear;
- a Linear issue link (linear.app/<workspace>/issue/PLT-1234) in an item;
- a PR title that starts with one ("PLT-1234: ...", "[PLT-1234] ...");
- a branch name (you/plt-1234-short, plt1234) or an id written in a PR title or an item's text, once one of the sources above
  has shown its team prefix (PLT): so "UTF-8" or a branch named fix-2 is never a ticket.
A worker with none of these (athena's own, such as athena-tickets) has no ticket.

Each ticket sits in one stage of the board, left to right (STAGES): Filed, In progress, In review, Stuck, Approved · your go,
Auto-merge on, In merge queue, Merged; and answers (Reply, Discuss) for one row of the main screen, its target: its newest open item,
else its last PR's row, else its worker's. A ticket is placed by its last PR (the most recently opened one not closed unmerged), never
by the best of several. In merge queue holds only a PR the queue's own status says it holds right now (prs.with_queue); one the queue
dropped, for any reason, is back In review until it is fixed and queued again, its card saying why. An approved PR outside the queue
says whose move it is, and a stuck one that was never queued (checks failing, conflicts, not approved with no reviewer) says why,
never looking queued or quiet."""
import re
from dataclasses import dataclass, field, replace
from typing import Dict, List, Optional, Set

from athena.caps.dash.state import PR, Snapshot, pr_key
from athena.caps.dash.view import DONE_WINDOW, PILL_ITEM, Actions, Part, View, pr_from_report, pr_number_of, status_split

_TEXT = re.compile(r"(?<![A-Za-z0-9-])([A-Z]{2,6})-([0-9]{1,7})(?![A-Za-z0-9])")
_LEAD = re.compile(r"^\s*(?:\[([A-Za-z]{2,6})-([0-9]{1,7})\]|([A-Za-z]{2,6})-([0-9]{1,7})\s*:)")
_BRANCH = re.compile(r"(?:^|/)([A-Za-z]{2,6})-?([0-9]{1,7})(?=$|[-_/.])")
_LINEAR = re.compile(r"https://linear\.app/([A-Za-z0-9_-]+)/issue/([A-Za-z]{2,6})-([0-9]{1,7})")
_ROW_TICKET = re.compile(r"^[a-z]{2,6}-[1-9][0-9]{0,6}$")

# The board's columns, left to right: (key, heading).
STAGES = (("filed", "Filed"), ("progress", "In progress"), ("review", "In review"), ("stuck", "Stuck"),
          ("approved", "Approved · your go"), ("automerge", "Auto-merge on"), ("queued", "In merge queue"), ("merged", "Merged"))
_ORDER = {k: i for i, (k, _) in enumerate(STAGES)}


def norm(prefix: str, number: str) -> str:
    """PLT-1234 from ("plt", "01234"); empty for a number 0."""
    n = int(number)
    return f"{prefix.upper()}-{n}" if n > 0 else ""


def ticket_id(text: str) -> str:
    """A ticket id as typed (plt-1234, PLT-01234), upper-cased and checked; empty when it is not one."""
    m = re.match(r"^\s*([A-Za-z]{2,6})-([0-9]{1,7})\s*$", text or "")
    return norm(m.group(1), m.group(2)) if m else ""


def from_linear(linear: str) -> Set[str]:
    """A worker's ledger --linear: the most trusted source, any team prefix."""
    t = ticket_id(linear)
    return {t} if t else set()


def from_title_lead(title: str) -> Set[str]:
    """A PR title that starts with a ticket id, as Linear's own branch and PR titles do: PLT-1234: ..., [PLT-1234] ..."""
    m = _LEAD.match(title or "")
    t = norm(m.group(1) or m.group(3), m.group(2) or m.group(4)) if m else ""
    return {t} if t else set()


def from_links(text: str) -> Set[str]:
    return {t for t in (norm(m.group(2), m.group(3)) for m in _LINEAR.finditer(text or "")) if t}


def workspace_of(asks) -> str:
    """The Linear workspace an item's link names, for a page with none set: the first one found."""
    for a in asks:
        for text in [link.url for link in a.links] + [a.text, a.body]:
            m = _LINEAR.search(text or "")
            if m:
                return m.group(1)
    return ""


def from_text(text: str, known: Set[str]) -> Set[str]:
    """Ticket ids written in upper case anywhere in a title or an item, of a team prefix already known."""
    out = from_links(text)
    for m in _TEXT.finditer(text or ""):
        if m.group(1) in known:
            t = norm(m.group(1), m.group(2))
            if t:
                out.add(t)
    return out


def _known_only(ids: Set[str], known: Set[str]) -> Set[str]:
    return {t for t in ids if t.split("-")[0] in known}


def from_branch(branch: str, known: Set[str]) -> Set[str]:
    """A branch's ticket, any case, with or without its dash (you/plt-1234-short, plt1234), of a known team prefix."""
    out = set()
    for m in _BRANCH.finditer(branch or ""):
        if m.group(1).upper() in known:
            t = norm(m.group(1), m.group(2))
            if t:
                out.add(t)
    return out


@dataclass
class TicketPR:
    """One PR of a ticket, with where it stands."""
    key: str = ""
    url: str = ""
    text: str = ""  # owner/name#n as the line shows it: name#n
    title: str = ""
    state: str = ""  # draft, open, merged, closed
    label: str = ""  # whose move it is, as the main screen's row says
    checks: str = ""
    review: str = ""
    waits_on: str = ""  # "#n": the open PR this one is stacked on
    split: List[Part] = field(default_factory=list)
    branch: str = ""
    approved: bool = False  # GitHub's review decision, or its move, says approved
    auto_merge: bool = False  # GitHub's autoMergeRequest is set
    queued: bool = False  # in the merge queue, by the queue's own status (prs.with_queue)
    your_go: bool = False  # its move is the human's merge: approved and green, or green with no review required
    stuck: str = ""  # why an open PR is stuck: checks failing, conflicts, dropped from the queue, not approved, no reviewer
    dropped: bool = False  # the merge queue dropped it (prs.with_queue): back in review until it is queued again
    created: float = 0.0  # when it was opened: a ticket is placed by its last PR
    number: int = 0

    def stage(self) -> str:
        """An open or draft PR's stage on the board; empty for one merged, closed or unknown."""
        if self.state == "draft":
            return "progress"
        if self.state != "open":
            return ""
        if self.queued:
            return "queued"
        if self.dropped:
            return "review"  # kicked out of the queue, for whatever reason: in review until fixed and queued again
        if self.stuck:
            return "stuck"
        if self.approved and self.auto_merge:
            return "automerge"
        if self.approved or self.your_go:
            return "approved"
        return "review"


@dataclass
class Branch:
    """A worker's branch that has no PR yet."""
    repo: str = ""
    name: str = ""
    worker: str = ""


@dataclass
class Ticket:
    id: str = ""
    title: str = ""
    url: str = ""  # its Linear issue, where a workspace is set
    worker: str = ""  # its live worker
    worker_label: str = ""  # that worker's row label on the main screen
    workers: List[str] = field(default_factory=list)
    state: str = ""
    icon: str = ""
    prs: List[TicketPR] = field(default_factory=list)
    branches: List[Branch] = field(default_factory=list)
    items: List[str] = field(default_factory=list)  # open items that name it
    when: float = 0.0
    active: bool = False
    stage: str = "filed"  # its board column (STAGES)
    target: str = ""  # the row its Reply and Discuss answer: an item's id, pr:<owner/name#n> or w-<worker>
    session: str = ""  # its live worker's Rex session, which Show brings to the front

    def search(self) -> str:
        parts = [self.id, self.title, self.worker, self.state] + [p.text for p in self.prs] + [b.name for b in self.branches]
        return " ".join(" ".join(parts).split()).lower()


@dataclass
class Index:
    """Every ticket athena tracks, and which worker, PR and item each belongs to."""
    tickets: Dict[str, Ticket] = field(default_factory=dict)
    shown: List[Ticket] = field(default_factory=list)  # the view's tickets: open ones, and closed ones of the last two weeks
    by_worker: Dict[str, Set[str]] = field(default_factory=dict)
    by_pr: Dict[str, Set[str]] = field(default_factory=dict)
    by_item: Dict[str, Set[str]] = field(default_factory=dict)
    answers: Dict[str, Actions] = field(default_factory=dict)  # each shown ticket's target: its Reply and Discuss

    def column(self, stage: str) -> List[Ticket]:
        return [t for t in self.shown if t.stage == stage]

    def of_row(self, it) -> List[str]:
        """The tickets a main screen row belongs to: by its worker, its PR and its item."""
        out = set()
        if it.id.startswith("w-"):
            out |= self.by_worker.get(it.id[2:], set())
        if it.id.startswith("ask-"):
            out |= self.by_item.get(it.id[4:], set())
        if it.item:
            out |= self.by_item.get(it.item, set())
        key = pr_key(it.raw_pr.url) if it.raw_pr is not None else pr_key(it.pr.url) if it.pr is not None else ""
        if key:
            out |= self.by_pr.get(key, set())
        return sorted(out)


def _merge(old: Optional[PR], new: PR) -> PR:
    """The newer reading of a PR, keeping what only the older one knew (its title, branch, base and owner)."""
    new = replace(new)  # a copy: the view's rows hold the snapshot's own
    if old is None:
        return new
    for attr in ("title", "branch", "base", "owner"):
        if not getattr(new, attr):
            setattr(new, attr, getattr(old, attr))
    return new


def _repo(path: str) -> str:
    return path.rstrip("/").rsplit("/", 1)[-1] if path else ""


def _pr_state(p: PR) -> str:
    """Where GitHub last said it was; unknown when athena only recorded its URL (a report's, or a retirement's with no summary)."""
    if p.state == "MERGED":
        return "merged"
    if p.state == "CLOSED":
        return "closed"
    if p.state != "OPEN":
        return "unknown"
    return "draft" if p.draft else "open"


def _strip_lead(title: str) -> str:
    m = _LEAD.match(title or "")
    return title[m.end():].lstrip(" :]-–—") if m else title


def build(s: Snapshot, v: View, now: float, linear_workspace: str = "") -> Index:
    linear_workspace = linear_workspace or s.linear_workspace or workspace_of(s.asks)
    # Every PR athena knows of, newest reading last: a retired worker's from history, a live one's from the watch, a report's,
    # then the PRs athena follows.
    prs: Dict[str, PR] = {}
    owner: Dict[str, str] = {}
    seen_at: Dict[str, float] = {}
    for h in s.history:
        if h.pr is not None and pr_key(h.pr.url):
            k = pr_key(h.pr.url)
            prs[k], owner[k], seen_at[k] = _merge(prs.get(k), h.pr), h.name, max(seen_at.get(k, 0.0), h.ts)
    live = {w.name for w in s.workers if w.state == "live"}
    for name, hook in s.hooks.items():
        p = pr_from_report(hook.report, hook.last_report)
        if p is not None and pr_key(p.url) and pr_key(p.url) not in prs:
            prs[pr_key(p.url)], owner[pr_key(p.url)] = p, name
    if s.watch:
        for name, ww in s.watch.workers.items():
            if ww.pr is not None and pr_key(ww.pr.url):
                k = pr_key(ww.pr.url)
                prs[k], owner[k] = _merge(prs.get(k), ww.pr), name
        for p in s.watch.prs.values():
            k = pr_key(p.url)
            if k:
                prs[k] = _merge(prs.get(k), p)
                if p.owner:
                    owner[k] = p.owner

    known = set()
    for w in s.workers:
        known |= {t.split("-")[0] for t in from_linear(w.linear)}
    for p in prs.values():
        known |= {t.split("-")[0] for t in from_title_lead(p.title)}
    for a in s.asks:
        known |= {t.split("-")[0] for t in from_links(" ".join([a.text, a.body] + [link.url for link in a.links]))}

    idx = Index()

    def add(table, key, ids):
        if ids:
            table.setdefault(key, set()).update(ids)

    workers = {w.name: w for w in s.workers}
    for w in s.workers:
        add(idx.by_worker, w.name, from_linear(w.linear) or from_branch(w.branch, known))
    for k, p in prs.items():
        ids = from_text(p.title, known) | _known_only(from_title_lead(p.title), known) | from_branch(p.branch, known)
        if not ids and owner.get(k) in idx.by_worker:
            ids = set(idx.by_worker[owner[k]])
        add(idx.by_pr, k, ids)
        if owner.get(k) in workers and owner[k] not in idx.by_worker:
            add(idx.by_worker, owner[k], ids)  # a worker with no --linear whose PR names one
    for a in s.asks:
        ids = from_text(" ".join([a.name, a.text, a.why, a.words]), known) | from_links(" ".join(link.url for link in a.links))
        if a.pr:
            ids |= idx.by_pr.get(a.pr, set())
        for w in a.workers:
            ids |= idx.by_worker.get(w, set())
        add(idx.by_item, a.id, ids)

    def ticket(t) -> Ticket:
        if t not in idx.tickets:
            idx.tickets[t] = Ticket(id=t, url=f"https://linear.app/{linear_workspace}/issue/{t}" if linear_workspace else "")
        return idx.tickets[t]

    rows = {it.id: it for group in (v.needs_you, v.ready, v.awaiting, v.in_progress, v.done) for it in group}
    waits = {}
    labels = {}
    for it in rows.values():
        if it.raw_pr is not None and pr_key(it.raw_pr.url):
            if it.waits_on:
                waits[pr_key(it.raw_pr.url)] = it.waits_on
            if it.moved:
                labels.setdefault(pr_key(it.raw_pr.url), it.label)  # a PR's own row: whose move it is
    has_pr = {owner[k] for k in prs if k in owner} | {w.name for w in s.workers if w.branch in {p.branch for p in prs.values()}}
    for w in sorted(s.workers, key=lambda w: w.updated):
        for t in sorted(idx.by_worker.get(w.name, ())):
            tk = ticket(t)
            tk.workers.append(w.name)
            tk.title = w.title or tk.title
            tk.when = max(tk.when, w.updated)
            if w.state == "live":
                tk.worker, tk.active = w.name, True
                row = rows.get("w-" + w.name)
                tk.worker_label = row.label if row is not None else "live"
                session = s.sessions.get(w.name) or {}
                tk.session = str(session.get("id") or "") if session.get("seen") is not False else ""
            if w.branch and w.name not in has_pr:
                tk.branches.append(Branch(repo=_repo(w.repo), name=w.branch, worker=w.name))
    for k in sorted(prs, key=lambda k: (k.split("#")[0], pr_number_of(k))):
        p = prs[k]
        for t in sorted(idx.by_pr.get(k, ())):
            tk = ticket(t)
            tp = TicketPR(key=k, url=p.url, text=k.split("/", 1)[-1], title=_strip_lead(p.title), state=_pr_state(p), checks=p.checks,
                          review={"APPROVED": "approved", "CHANGES_REQUESTED": "changes requested"}.get(p.review, ""),
                          waits_on=waits.get(k, ""), branch=p.branch, label=labels.get(k, p.move.label if p.move else ""),
                          approved=approved(p), auto_merge=p.auto_merge, queued=p.queued, stuck=stuck_why(p),
                          your_go=p.move is not None and p.move.kind in ("approved", "mergeable"), dropped=p.dropped and not p.queued,
                          created=p.created, number=p.number)
            if tp.state == "open":
                tp.split = status_split(p, k, v.posted)
                tk.active = True
            elif tp.state == "draft":
                tk.active = True
            tk.prs.append(tp)
            if not tk.title:
                tk.title = tp.title
            tk.when = max(tk.when, p.created, p.fetched, seen_at.get(k, 0.0))
    for a in s.asks:
        for t in sorted(idx.by_item.get(a.id, ())):
            tk = ticket(t)
            if a.open():
                tk.items.append(a.id)
                tk.active = True
            tk.when = max(tk.when, a.updated, a.created)
    asks = {a.id: a for a in s.asks}
    for tk in idx.tickets.values():
        tk.state, tk.icon = _state(tk)
        tk.title = tk.title or tk.id
        tk.stage = stage(tk)
        tk.target = target(tk, asks)
        if tk.state in ("in review", "in review, held back") and tk.stage in _WORDS:
            tk.state = _WORDS[tk.stage](tk)
    idx.shown = sorted((tk for tk in idx.tickets.values() if tk.active or now - tk.when < DONE_WINDOW),
                       key=lambda tk: (not tk.active, -tk.when, tk.id))
    for tk in idx.shown:
        if tk.target:
            # A decision takes one answer at a time, from its ticket as from its row.
            hides = tk.target in asks and asks[tk.target].kind == "decision"
            idx.answers[tk.target] = Actions(item=tk.target, reply=True, discuss=True, hides=hides)
    return idx


def approved(p: PR) -> bool:
    """GitHub's review decision says approved, or the PR's move does (approved · in merge queue, approved · auto-merge on)."""
    return p.review == "APPROVED" or (p.move is not None and (p.move.kind == "approved" or p.move.label.startswith("approved")))


WORKER_HOLDS = ("working", "reviewing", "changes", "draft")  # a live worker or athena's review still has it: failing checks are theirs


def stuck_why(p: PR) -> str:
    """Why an open PR outside the merge queue is stuck, or empty: its checks fail, it conflicts with its base, the bot merge queue
    dropped it, or nobody approved it and no reviewer is asked. A PR a live worker still has (WORKER_HOLDS) is stuck only on a
    conflict or a drop: failing checks and no reviewer are its worker's next step."""
    if p.state != "OPEN" or p.draft or p.queued:
        return ""
    held = p.move is not None and p.move.kind in WORKER_HOLDS
    if p.checks == "failure" and not held:
        return "checks failing"
    if p.mergeable == "CONFLICTING":
        return "conflicts"
    if p.dropped:
        return "dropped from the queue"
    if held or approved(p) or p.requested:
        return ""
    if p.move is not None:
        return "not approved, no reviewer" if p.move.kind == "unrequested" else ""
    return "not approved, no reviewer" if p.review == "REVIEW_REQUIRED" else ""


def last_pr(tk: Ticket) -> Optional[TicketPR]:
    """The ticket's last PR: the most recently opened one (by GitHub's createdAt, then number), never one closed unmerged, which
    was given up or replaced. A card is a ticket, so its column is this PR's, not the best or the least of several."""
    live = [p for p in tk.prs if p.state != "closed"]
    return max(live, key=lambda p: (p.created, p.number)) if live else None


def stage(tk: Ticket) -> str:
    """Its board column, from what athena records: its last PR's (last_pr): its own stage while open or draft, Merged once merged;
    else In progress while it has a live worker, a branch or a PR GitHub has not described; else Filed (named, nobody on it, or
    its PRs closed unmerged)."""
    last = last_pr(tk)
    if last is not None and last.stage():
        return last.stage()
    if last is not None and last.state == "merged":
        return "merged"
    if tk.worker or tk.branches or any(p.state == "unknown" for p in tk.prs):
        return "progress"
    return "filed"


def _open(tk: Ticket) -> List[TicketPR]:
    return [p for p in tk.prs if p.state == "open"]


def _stuck_word(tk: Ticket) -> str:
    last = last_pr(tk)
    return "stuck: " + (last.stuck if last is not None and last.stuck else "; ".join(dict.fromkeys(p.stuck for p in _open(tk) if p.stuck)))


def _review_word(tk: Ticket) -> str:
    """In review, or back in it: its last PR left the merge queue, and why."""
    last = last_pr(tk)
    if last is None or not last.dropped:
        return tk.state
    why = last.stuck if last.stuck and last.stuck != "dropped from the queue" else ""
    return "back in review: dropped from the merge queue" + (f" · {why}" if why else "")


def _approved_word(tk: Ticket) -> str:
    """An Approved · your go ticket's word: whose move, as its PR's row says it (approved · your go to merge)."""
    labels = [p.label for p in _open(tk) if p.stage() == "approved" and p.label]
    return labels[0] if labels else "approved · your go to merge"


_WORDS = {"review": _review_word, "stuck": _stuck_word, "approved": _approved_word, "automerge": lambda tk: "approved · auto-merge on, not queued yet",
          "queued": lambda tk: "in merge queue"}


def target(tk: Ticket, asks) -> str:
    """The row a ticket's Reply and Discuss answer, as `athena ask queue` names it: its newest open item, else the PR its
    stage comes from (its last PR, else its newest), else its live worker's row; else none, and its card offers no answer."""
    if tk.items:
        return max(tk.items, key=lambda i: (asks[i].created if i in asks else 0, i))
    if tk.prs:
        p = last_pr(tk) or max(tk.prs, key=lambda p: (p.created, pr_number_of(p.key)))
        return PILL_ITEM + p.key
    return "w-" + tk.worker if tk.worker else ""  # a live one's: a retired worker has no row to answer, as on the main screen


def _state(tk: Ticket):
    """A ticket's one word, and its glyph: where its PRs stand, else its worker's."""
    states = [p.state for p in tk.prs if p.state != "unknown"]
    if "open" in states:
        if any(any(part.state == "bad" for part in p.split) for p in tk.prs if p.state == "open"):
            return "in review, held back", "fail"
        return "in review", "review"
    if "draft" in states:
        return "draft", "pr"
    if states and all(st == "merged" for st in states):
        return "merged", "merged"
    if states:
        return "closed", "retired"
    if tk.prs and not tk.worker:
        return "PR state unknown", "pr"
    if tk.worker:
        return "working, no PR yet", "working"
    if tk.items:
        return "named in items", "note"
    return "no PR", "idle"


def mark(v: View, idx: Index):
    """Each main screen row says which tickets it belongs to, for the ticket filter."""
    for group in (v.needs_you, v.ready, v.awaiting, v.in_progress, v.done):
        for it in group:
            it.tickets = idx.of_row(it)


def filter_id(text: str) -> str:
    """The ?ticket= of the main screen's filter, checked: PLT-1234 or empty."""
    t = ticket_id(text)
    return t if t and _ROW_TICKET.match(t.lower()) else ""
