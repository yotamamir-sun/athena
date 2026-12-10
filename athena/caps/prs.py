"""PR following: what `gh` says, reduced to what HQ acts on, and whose move each PR waits on. A repo not on GitHub never reaches gh."""
import json
import re
import subprocess
import sys
import threading
import time

from athena.cli import UserError
from athena.kernel import caps, config, gitops, lab, ledger, store, world

SUMMARY = "follow PRs: checks, reviews, whose move, stacks and threads"
FIELDS = ("number,url,title,state,isDraft,reviewDecision,headRefOid,mergeable,statusCheckRollup,comments,reviews,"
          "reviewRequests,latestReviews,autoMergeRequest,mergeStateStatus,baseRefName,headRefName,author,createdAt")
BOTS = {"github-actions", "github-advanced-security", "copilot", "linear-code"}
# Expected bot status messages: the one list of them (docs/watch.md, "Expected bot status messages"). Each is a login (gh drops
# `[bot]`) and the text that opens the body; one of these never wakes HQ, and anything else from the same bot still does.
STATUS_COMMENTS = (("sun-merge-queue", "<!-- merge-queue -->", "merge queue status"),)
AUTO_APPROVALS = (("github-actions", "Auto-approved by low-complexity-auto-approve", "low-complexity auto-approver"),)
FETCH_EVERY = 120
RATE_BACKOFF = 900
GH_TIMEOUT = 30  # one gh call, on the wall clock (world.run); past it the call is killed and its item skipped this round
_latest = {}
_fetcher = None
last_error = None


class GhError(Exception):
    pass


def gh(*args, timeout=None) -> str:
    timeout = GH_TIMEOUT if timeout is None else timeout
    try:
        proc = world.run("gh", *args, timeout=timeout)
    except subprocess.TimeoutExpired:
        what = " ".join(str(a).split("\n")[0][:40] for a in ("gh", *args[:3]))  # never a GraphQL query whole
        from athena.caps.watch import suppress
        suppress(f"{what} timed out after {timeout:g}s: killed, skipped this round")
        raise GhError(f"{what} timed out after {timeout:g}s")
    except (OSError, subprocess.SubprocessError) as exc:
        raise GhError(str(exc))
    if proc.returncode:
        raise GhError((proc.stderr or proc.stdout).strip()[:300])
    return proc.stdout


def is_bot(author) -> bool:
    author = author if isinstance(author, dict) else {}
    login = str(author.get("login") or "").lower()
    return (login in BOTS or login in (config.rex("bots") or []) or login.startswith("copilot-") or login.endswith("[bot]")
            or author.get("is_bot") is True or author.get("__typename") == "Bot")


_FAILED = ("FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE")
_WAITING = ("PENDING", "QUEUED", "IN_PROGRESS", "EXPECTED", "WAITING", "REQUESTED")
_QUEUE_CHECK = re.compile(r"^merge[ _-]?queue$", re.I)


def _state(check) -> str:
    return str(check.get("conclusion") or check.get("state") or check.get("status") or "").upper()


def latest_runs(rollup) -> list:
    """Each check's latest run: a rerun replaces the run it reran, failed or not. A check is its workflow and name (a status, its
    context); the latest is the one started last, a run still going counting as the newest. Entries with no name are each their own."""
    latest, order = {}, []
    for i, c in enumerate(rollup or []):
        if not isinstance(c, dict):
            continue
        name = c.get("name") or c.get("context") or ""
        key = (c.get("workflowName") or "", name) if name else ("", f"#{i}")
        started = str(c.get("startedAt") or c.get("createdAt") or "")
        rank = (not c.get("completedAt") and _state(c) in _WAITING + ("",), started)  # unfinished first, then newest start
        if key not in latest:
            order.append(key)
            latest[key] = (rank, c)
        elif rank >= latest[key][0]:
            latest[key] = (rank, c)
    return [latest[k][1] for k in order]


def reduce_checks(rollup) -> str:
    """success, failure, pending or none, in the old athena's words: the watch's `checks` lines and watch.json carry them. Only each
    check's latest run counts, and a pending one is never failing. A bot queue's pending `merge-queue` status is a place in a queue (or
    a stale one after the PR left it), not CI: it is not counted."""
    states = [_state(c) for c in latest_runs(rollup)
              if not (_QUEUE_CHECK.match(c.get("name") or c.get("context") or "") and _state(c) in _WAITING)]
    if not states:
        return "none"
    if any(s in _FAILED for s in states):
        return "failure"
    if any(s in _WAITING or s == "" for s in states):
        return "pending"
    return "success"


_IN_QUEUE = re.compile(r"^\s*Position \d+ of \d+ in the merge queue", re.I)
_OUT_OF_QUEUE = re.compile(r"^\s*(?:left|not in) the merge queue\b", re.I)  # as follow._LEFT reads a drop
QUEUE_TEXT_AGE = 7 * 86400


def _queued(data) -> bool:
    """In GitHub's own merge queue (`isInMergeQueue`). A bot queue's pending `merge-queue` status is not enough: it stays pending after a
    drop ("Left the merge queue", "Not in the merge queue: <why>"), and gh's rollup leaves its text out. with_queue reads that text."""
    return bool(data.get("isInMergeQueue"))


def _queue_text_file():
    return store.path("run", "queue-text.json")


def queue_text(slug, head, at) -> tuple:
    """(the bot queue's `merge-queue` status text for this head, whether it is known) from the REST combined status, asked once per head
    and status time (`at`) and kept in run/queue-text.json; GitHub not answering keeps the last text for this head."""
    known = store.read_dict(_queue_text_file())
    key = f"{slug}@{head}".lower()
    last = known.get(key) if isinstance(known.get(key), dict) else None
    if last is not None and last.get("at") == at:
        return str(last.get("text") or ""), True
    try:
        found = json.loads(gh("api", f"repos/{slug}/commits/{head}/status") or "null")
    except (GhError, ValueError):
        return (str(last.get("text") or ""), True) if last is not None else ("", False)
    text = ""
    for status in (found or {}).get("statuses") or [] if isinstance(found, dict) else []:
        if _QUEUE_CHECK.match(str(status.get("context") or "")):
            text = str(status.get("description") or "")
            break
    now = time.time()
    keep = {k: v for k, v in known.items() if isinstance(v, dict) and now - float(v.get("ts") or 0) < QUEUE_TEXT_AGE}
    keep[key] = {"at": at, "text": text, "ts": now}
    store.write_json(_queue_text_file(), keep)
    return text, True


def with_queue(p: dict, slug) -> dict:
    """p, queued when a bot merge queue holds it: its `merge-queue` status is pending and its text says "Position n of m in the merge
    queue". Run where the PR is fetched, never on a render; anything else (left, not in the queue, unknown) is not queued. `dropped`:
    the queue kicked it out, for whatever reason, and it has not been queued again since (queue_head, then remember_drop)."""
    return remember_drop(queue_head(p, slug), slug)


def _dropped_file():
    return store.path("run", "queue-dropped.json")


def remember_drop(p: dict, slug) -> dict:
    """p, still `dropped` on a later head: a drop is known per head (that head's queue status), but the human's rule holds per PR,
    "back to in review until it's resolved and put back in the queue". A fix pushed to a new head has no queue status yet, and may
    fail its checks or conflict: it stays dropped. Kept per PR in run/queue-dropped.json, from the first drop until the queue holds
    it again or it is merged or closed."""
    if not slug or not p.get("number"):
        return p
    key = f"{slug}#{p['number']}".lower()
    known = store.read_dict(_dropped_file())
    if p.get("queued") or p.get("state") in ("MERGED", "CLOSED"):
        if key in known:
            known.pop(key)
            store.write_json(_dropped_file(), known)
        return p
    if p.get("dropped"):
        if key not in known:
            known[key] = {"head": p.get("head") or "", "at": time.time()}
            store.write_json(_dropped_file(), known)
    elif key in known:
        p["dropped"] = True
    return p


def queue_head(p: dict, slug) -> dict:
    """p, queued or dropped by its head's own `merge-queue` status: the queue's text says "Position n of m", or that it left or is
    not in the queue ("Left the merge queue", "Not in the merge queue: <why>"), read in the same call; or the status failed outright
    (no call)."""
    check = p.get("queue") if isinstance(p.get("queue"), dict) else None
    if p.get("queued") or not check or not slug or not p.get("head"):
        return p
    if check.get("state") in _FAILED:  # the queue's own status failed: kicked out, as a check that failed
        p["dropped"] = True
        return p
    if check.get("state") not in _WAITING:
        return p
    text, _ = queue_text(slug, p["head"], str(check.get("at") or ""))
    p["queued"] = bool(_IN_QUEUE.match(text))
    p["dropped"] = bool(_OUT_OF_QUEUE.match(text))
    return p


def _queue_check(data):
    """The bot queue's `merge-queue` status on the head as {state, at}, or None. gh's rollup leaves its description out, so whether
    it says the PR left the queue is read apart (follow.queue_drops), once per new `at`."""
    for check in data.get("statusCheckRollup") or []:
        if _QUEUE_CHECK.match(check.get("name") or check.get("context") or ""):
            return {"state": str(check.get("conclusion") or check.get("state") or check.get("status") or "").upper(),
                    "at": str(check.get("startedAt") or check.get("createdAt") or "")}
    return None


def _teammate_reviewed_at(data) -> str:
    """When a teammate last reviewed the PR (ISO time), or "": never the author's own review, a bot's or an account with no association."""
    author = str((data.get("author") or {}).get("login") or "").lower()
    times = []
    for r in data.get("latestReviews") or []:
        who = (r or {}).get("author") or {}
        login = str(who.get("login") or "").lower()
        if not login or login == author or is_bot(who) or r.get("authorAssociation") == "NONE":
            continue
        if isinstance(r.get("submittedAt"), str) and r["submittedAt"]:
            times.append(r["submittedAt"])
    return max(times, default="")


def known_shape(item, shapes) -> str:
    """The reason a comment or review is one of the expected bot messages in `shapes`, or "": its author and how its body opens."""
    item = item if isinstance(item, dict) else {}
    login = str((item.get("author") or {}).get("login") or "").lower().removesuffix("[bot]")
    body = str(item.get("body") or "").lstrip()
    return next((f"{who} {why}, expected" for who, opens, why in shapes if login == who and body.startswith(opens)), "")


def reduce(data: dict) -> dict:
    owner = str((data.get("author") or {}).get("login") or "").lower()
    said = list(data.get("comments") or []) + [r for r in data.get("reviews") or [] if r.get("body")]
    status = [why for why in (known_shape(c, STATUS_COMMENTS) for c in said) if why]
    humans = [c for c in said if not is_bot(c.get("author")) and not known_shape(c, STATUS_COMMENTS)
              and str((c.get("author") or {}).get("login") or "").lower() != owner]
    return {"number": data.get("number"), "url": data.get("url"), "title": data.get("title"), "state": data.get("state"),
            "draft": bool(data.get("isDraft")), "review": data.get("reviewDecision") or "",
            "head": data.get("headRefOid"), "mergeable": data.get("mergeable"),
            "checks": reduce_checks(data.get("statusCheckRollup")), "comments": len(humans),
            "all_comments": len(data.get("comments") or []) + len(data.get("reviews") or []),
            "requested": [n for n in ((r.get("name") or r.get("login") or r.get("slug") or "").strip()
                                      for r in data.get("reviewRequests") or []) if n],
            "reviews": {r["author"]["login"]: r.get("state") for r in data.get("latestReviews") or []
                        if (r.get("author") or {}).get("login")},
            "status_comments": len(status), "status_why": status[-1] if status else "",
            "auto_approved": {r["author"]["login"]: why for r in data.get("latestReviews") or []
                              if (r.get("author") or {}).get("login") and r.get("state") == "APPROVED"
                              for why in [known_shape(r, AUTO_APPROVALS)] if why},
            "teammate_reviewed_at": _teammate_reviewed_at(data), "queued": _queued(data), "queue": _queue_check(data), "author": owner,
            "auto_merge": bool(data.get("autoMergeRequest")), "base": data.get("baseRefName"),
            "branch": data.get("headRefName"), "merge_state": data.get("mergeStateStatus"), "created": data.get("createdAt") or ""}


def summary(repo, branch):
    """The PR of a branch, or None. Never raises: a missing or broken gh, or a non-GitHub repo, means no PR known."""
    try:
        slug = gitops.github_slug(repo)
        if not slug:
            return None
        found = json.loads(gh("pr", "view", branch, "--repo", slug, "--json", FIELDS) or "null")
        return with_queue({**reduce(found), "slug": slug}, slug) if found else None
    except GhError as exc:
        global last_error
        if "no pull requests found" not in str(exc).lower():
            last_error = str(exc)
        return None
    except (ValueError, gitops.GitError, lab.Refused):
        return None


def merged(repo, branch):
    """The branch's PR when it is MERGED into the default branch: its number, url, head and merge commit. None for anything
    else, a missing or broken gh included, so a caller that trusts it fails closed."""
    try:
        slug = gitops.github_slug(repo)
        if not (slug and branch):
            return None
        found = json.loads(gh("pr", "view", branch, "--repo", slug, "--json", "number,url,state,headRefOid,baseRefName,mergeCommit")
                           or "null")
        if not isinstance(found, dict) or found.get("state") != "MERGED" or found.get("baseRefName") != gitops.default_branch(repo):
            return None
    except (GhError, ValueError, gitops.GitError, lab.Refused):
        return None
    commit, head = (found.get("mergeCommit") or {}).get("oid"), found.get("headRefOid")
    if not (commit and head):
        return None
    return {"number": found.get("number"), "url": found.get("url"), "head": head, "merge_commit": commit}


def same_head(a, b) -> bool:
    """Two shas name one commit: one is a prefix of the other, at least 7 hex digits, any case."""
    a, b = str(a or "").lower(), str(b or "").lower()
    if min(len(a), len(b)) < 7 or not re.fullmatch(r"[0-9a-f]+", a + b):
        return False
    return a.startswith(b) or b.startswith(a)


SECTION = {"approved": "you", "mergeable": "you", "unrequested": "you", "awaiting": "awaiting"}
WHO = {"working": "worker", "draft": "worker", "failing": "ci", "pending": "ci", "changes": "worker", "queued": "nobody", "reviewing": "athena",
       "awaiting": "teammate", "unrequested": "you", "approved": "you", "mergeable": "you", "merged": "nobody", "closed": "nobody"}


UNSENT = "not sent for review"


def move(p: dict, live: bool, human_merge: bool, review=None, reported=False, ci=None, posted=None, channel=False) -> dict:
    """Whose move a PR waits on, as the old athena's pr.move says it: {label, kind, needs, human_merge}, with who, what and section
    for this dashboard, and gated: a live worker's PR that athena's gate (its DONE report, then HQ's review at its head) still holds. A merge is the human's only once checks are green (or the repo runs no CI, `ci` False), and a live worker's PR
    only once it reported DONE and HQ's review passed at its head. `posted`: when it was posted in #open-prs. `channel`: config
    open_prs_channel is set, so a PR is sent for review only once it has a reviewer requested AND was posted there: until then it is
    the human's move, `not sent for review`, whatever half is done. Without a channel, a requested reviewer alone sends it, and a PR
    with none requested waits on a teammate from its post, until one reviews it after the post."""
    def out(label, kind, needs):
        section = "you" if needs else SECTION.get(kind, "flight") if kind in ("awaiting",) else "flight"
        if kind in ("merged", "closed"):
            section = "done"
        return {"label": label, "kind": kind, "needs": needs, "human_merge": human_merge, "who": "you" if needs else WHO.get(kind, "nobody"),
                "what": label, "section": section, "gated": held_by_gate()}

    def held_by_gate():
        """athena's gate holds this live worker's PR, whatever its checks read: an item on it carries no send buttons (dash view)."""
        if not live:
            return False
        if not reported:
            return True
        verdict = review if isinstance(review, dict) else {}
        return not (same_head(verdict.get("head"), p.get("head")) and verdict.get("verdict") == "pass")
    if p.get("state") == "MERGED":
        return out("merged", "merged", False)
    if p.get("state") == "CLOSED":
        return out("closed", "closed", False)

    def starting():
        return out("checks starting" if p.get("checks") == "none" else "checks running", "pending", False)

    def athena_review():
        verdict = review if isinstance(review, dict) else {}
        current = same_head(verdict.get("head"), p.get("head"))
        if current and verdict.get("verdict") == "pass":
            return None
        if current and verdict.get("verdict") == "fail":
            return out("review findings · worker fixing", "changes", False)
        return out("in review · athena", "reviewing", False)

    def gate():
        """A live worker's PR shows its worker's own state until it reported DONE, then HQ's review until that passed."""
        if not live:
            return None
        if not reported:
            return out("working", "working", False)
        return athena_review()

    requested = list(p.get("requested") or [])
    green = p.get("checks") == "success" or p.get("checks") == "none" and ci is False
    if p.get("draft"):
        return out("draft", "draft", False)
    if p.get("queued"):  # in a merge queue it is never the human's move, whatever the checks read meanwhile
        return out("approved · in merge queue" if p.get("review") == "APPROVED" else "in merge queue", "queued", False)
    if p.get("checks") == "failure":
        return out("checks failing", "failing", not live)
    if p.get("review") == "CHANGES_REQUESTED":
        asked = [who for who, state in (p.get("reviews") or {}).items() if state == "CHANGES_REQUESTED"]
        if not (requested and asked and all(who in requested for who in asked)):
            return out("changes requested · worker fixing", "changes", False) if live else out("changes requested", "changes", True)
    elif p.get("review") == "APPROVED":
        if p.get("queued"):
            return out("approved · in merge queue", "queued", False)
        if p.get("auto_merge"):
            return out("approved · auto-merge on", "queued", False)
        if not green:
            return starting()
        return gate() or out("approved · yours to merge" if human_merge else "approved · your go to merge", "approved", True)
    if requested:
        if channel and posted is None:  # reviewers requested (by hand, or wrongly by HQ) but not posted: not sent
            return gate() or out(UNSENT, "unrequested", True)
        shown = ", ".join(requested[:3]) + (f" +{len(requested) - 3}" if len(requested) > 3 else "")
        return out("awaiting review · " + shown, "awaiting", False)
    if p.get("review") == "REVIEW_REQUIRED":
        held = gate()
        if held:
            return held
        if channel:  # posted or not, no reviewer requested: not sent
            return out(UNSENT, "unrequested", True)
        try:
            counts = posted is not None and _posted_counts(posted, p.get("teammate_reviewed_at"))
        except ValueError:
            counts = False
        if counts:
            return out("posted in #open-prs", "awaiting", False)
        return out("no reviewer requested", "unrequested", True)
    if p.get("queued"):
        return out("in merge queue", "queued", False)
    if p.get("auto_merge"):
        return out("auto-merge on", "queued", False)
    if not green:
        return starting()
    return gate() or out("yours to merge" if human_merge else "your go to merge", "mergeable", True)


def _posted_counts(posted, reviewed_at) -> bool:
    """A post in #open-prs counts until a teammate reviews the PR after it."""
    if not reviewed_at:
        return True
    from datetime import datetime
    return float(posted) > datetime.fromisoformat(str(reviewed_at).replace("Z", "+00:00")).timestamp()


def posted() -> dict:
    """open-prs-posted.json, `{"owner/name#n": "<ts>"}`, as the old athena and its dash read it; {} when unreadable."""
    data = store.read_dict(store.path("open-prs-posted.json"))
    out = {}
    for key, value in data.items():
        if isinstance(key, str) and re.fullmatch(r"[\w.-]+/[\w.-]+#\d+", key) and isinstance(value, (str, int, float)) \
                and not isinstance(value, bool):
            try:
                out[key.lower()] = str(float(value) and value)
            except ValueError:
                continue
    return out


_CI = {}
CI_TTL = 24 * 3600


def has_ci(slug, wait=False):
    """Whether a repo runs GitHub Actions, asked at most once a day; None when GitHub can't say, which waits for checks. The ask runs on
    PR fetch's own thread (`wait`), so the watch's loop never waits on GitHub: there, the last answer (or None) stands."""
    known, asked = _CI.get(slug, (None, None))
    if asked is not None and time.time() - asked < CI_TTL:
        return known
    return _ask_ci(slug) if wait else known


def _ask_ci(slug):
    known, _ = _CI.get(slug, (None, None))
    try:
        gh("api", f"repos/{slug}/contents/.github/workflows", "--silent")
        found = True
    except GhError as exc:
        found = False if "404" in str(exc) or "Not Found" in str(exc) else None
    if found is None:  # a failed ask keeps the last answer for a day; never known, it asks again next time
        if slug in _CI:
            _CI[slug] = (known, time.time())
        return known
    _CI[slug] = (found, time.time())
    return found


def stacks() -> list:
    return store.read_dict(store.path("stack.json")).get("stacks") or []


def set_stack(repo, prs) -> list:
    """Register a chain of stacked PRs, bottom first. A repo holds as many chains as it has stacks: the new chain replaces only
    the ones it shares a PR with, so a second stack in the same repo sits beside the first. A file written when a repo held one
    chain reads the same."""
    chain = [int(p) for p in prs]
    if not chain:
        return clear_stack(repo)
    data = [c for c in stacks() if not _same_repo(c, repo) or not set(chain) & set(_chain_prs(c))]
    data.append({"repo": repo, "prs": chain})
    store.write_json(store.path("stack.json"), {"stacks": data})
    return data


def clear_stack(repo, prs=()) -> list:
    """Drop a repo's chains: every one, or with PRs named, only the chains holding one of them."""
    named = {int(p) for p in prs}
    data = [c for c in stacks() if not _same_repo(c, repo) or named and not named & set(_chain_prs(c))]
    store.write_json(store.path("stack.json"), {"stacks": data})
    return data


def _same_repo(chain, repo) -> bool:
    return str(chain.get("repo") or "").lower() == str(repo or "").lower()


def _chain_prs(chain) -> list:
    return [n for n in chain.get("prs") or [] if isinstance(n, int) and not isinstance(n, bool)]


THREAD_PAGES = 10


def threads(slug, number) -> list:
    """A PR's unresolved review threads, every page of them: GitHub lists threads oldest first, so one page of 100 never showed the
    newest on a PR with more."""
    owner, name = slug.split("/", 1)
    query = ("query($o:String!,$n:String!,$p:Int!,$c:String){repository(owner:$o,name:$n){pullRequest(number:$p){"
             "reviewThreads(first:100,after:$c){pageInfo{hasNextPage endCursor}"
             "nodes{id isResolved isOutdated path line comments(first:1){nodes{author{login __typename} body url}}}}}}}")
    nodes, cursor = [], None
    for _ in range(THREAD_PAGES):
        out = json.loads(gh("api", "graphql", "-f", f"query={query}", "-F", f"o={owner}", "-F", f"n={name}", "-F", f"p={number}",
                            *(("-f", f"c={cursor}") if cursor else ())))
        found = out["data"]["repository"]["pullRequest"]["reviewThreads"]
        nodes += found["nodes"]
        cursor = (found.get("pageInfo") or {}).get("endCursor") if (found.get("pageInfo") or {}).get("hasNextPage") else None
        if not cursor:
            break
    rows = []
    for node in nodes:
        if node.get("isResolved"):
            continue
        first = (node.get("comments", {}).get("nodes") or [{}])[0]
        rows.append({"id": node["id"], "author": (first.get("author") or {}).get("login"),
                     "bot": is_bot(first.get("author")), "path": node.get("path"), "line": node.get("line"),
                     "outdated": node.get("isOutdated"), "body": (first.get("body") or "")[:300], "url": first.get("url")})
    return rows


def _pr_ref(text):
    found = re.fullmatch(r"([\w.-]+/[\w.-]+)#(\d+)", text) or re.search(r"github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)", text)
    return (found.group(1), int(found.group(2))) if found else None


def _kind_of(error):
    """What a failed `gh` means, since each one wants something else from a person."""
    text = str(error).lower()
    if "rate limit" in text:
        return "rate limit: backing off"
    if "auth login" in text or "http 401" in text or "not logged" in text:
        return "sign in with gh auth login: its session has expired"
    return f"cannot reach GitHub: {str(error)[:120]}"


def _fetch_all(rows):
    global last_error
    last_error = None
    for r in rows:
        if r.get("repo") and r.get("branch"):
            found = summary(r["repo"], r["branch"])
            if found and found.get("checks") == "none" and found.get("state") == "OPEN" and found.get("slug"):
                has_ci(found["slug"], wait=True)
            if found:
                _latest[r["name"]] = {**found, "fetched": time.time()}
    tick_file = store.path("run", "prs-tick.json")
    if last_error and "rate limit" in last_error.lower():
        store.write_json(tick_file, {"ts": time.time() + RATE_BACKOFF, "why": "rate limit"})
    elif float(store.read_dict(tick_file).get("ts") or 0) > time.time():
        store.write_json(tick_file, {"ts": time.time()})
    store.write_json(_source(), {"ts": time.time(), "trouble": _kind_of(last_error) if last_error else None})


def _source():
    return store.path("run", "github.json")


def checks(ctx):
    """GitHub's own state: slow or out of quota never reads as a dead watch, and each kind of trouble says what it wants."""
    known = store.read_dict(_source())
    trouble = known.get("trouble")
    return [caps.Check("github", not trouble, trouble or "ok")]


def refresh(rows, wait=False):
    """On its own thread, one at a time: a slow GitHub never holds up the watch's loop."""
    global _fetcher
    if _fetcher and _fetcher.is_alive():
        return
    _fetcher = threading.Thread(target=_fetch_all, args=(rows,), daemon=True)
    _fetcher.start()
    if wait:
        _fetcher.join()


def snapshot_workers(rows, fetch: bool, prev: dict, wait=False) -> dict:
    """The `pr` for each live worker row: the fetcher's newest, else last seen. Each carries when it was fetched."""
    if fetch:
        refresh(rows, wait)
    out = {}
    for r in rows:
        known = _latest.get(r["name"]) or (prev.get(r["name"]) or {}).get("pr")
        out[r["name"]] = None if known and known.get("branch") not in (None, r.get("branch")) else known  # a name is reused; a branch isn't this life's
        if out[r["name"]]:
            out[r["name"]]["move"] = move_of(out[r["name"]], True, r.get("repo") or "", r.get("athena_review"),
                                             str((r.get("report") or {}).get("status") or "").upper().startswith("DONE"))
    return out


def move_of(p, live, repo, review=None, reported=False) -> dict:
    """`move` with what it reads from config, GitHub and open-prs-posted.json filled in."""
    slug = p.get("slug") or (_pr_ref(p.get("url") or "") or ("",))[0]
    human = config.listed("human_merge_repos", repo) or bool(slug and config.listed("human_merge_repos", slug))
    ci = has_ci(slug) if p.get("checks") == "none" and slug and p.get("state") == "OPEN" else None
    key = f"{slug}#{p.get('number')}".lower() if slug else ""
    return move(p, live, human, review, reported, ci, posted().get(key), bool(config.get("open_prs_channel")))


def fetch_due(now) -> bool:
    state = store.read_dict(store.path("run", "prs-tick.json"))
    return now - float(state.get("ts") or 0) >= FETCH_EVERY


def _pr_cfg(p):
    p.add_argument("name")


def _pr(args):
    worker = ledger.get(args.name)
    if not worker:
        raise UserError(f"no worker named {args.name}")
    print(json.dumps(summary(worker.get("repo"), worker.get("branch")), indent=1))
    return 0


def _threads_cfg(p):
    p.add_argument("target", help="a worker, owner/repo#n or a PR URL")


def _threads(args):
    ref = _pr_ref(args.target)
    if not ref:
        worker = ledger.get(args.target) or {}
        found = summary(worker.get("repo"), worker.get("branch")) if worker else None
        if not found:
            print("GitHub cannot say")
            return 2
        ref = (found["slug"], found["number"])
    try:
        print(json.dumps(threads(*ref), indent=1))
    except (GhError, KeyError, ValueError) as exc:
        print(f"GitHub cannot say: {exc}")
        return 2
    return 0


def _stack_cfg(p):
    p.add_argument("action", nargs="?", choices=["set", "clear", "show"], default="show")
    p.add_argument("repo", nargs="?")
    p.add_argument("prs", nargs="*", help="set: the chain, bottom first; it replaces the repo's chains that share a PR with it. "
                                          "clear: only the chains holding these PRs (none: all the repo's)")


def _stack(args):
    if args.action in ("set", "clear"):
        if not args.repo:
            raise UserError("name the owner/repo")
        try:
            set_stack(args.repo, args.prs) if args.action == "set" else clear_stack(args.repo, args.prs)
        except ValueError:
            raise UserError("a PR is its number")
    print(json.dumps(stacks(), indent=1))
    return 0


def _openprs_cfg(p):
    p.add_argument("action", nargs="?", choices=["show", "add", "check"], default="show")
    p.add_argument("prs", nargs="*", help="owner/name#n or a PR's GitHub URL. add: posted just now. check: exit 0 when its post still "
                                          "counts (no teammate review since), 1 when a post is wanted, 2 when GitHub cannot say")


def _openprs_check(given) -> int:
    """0: the post still counts, so post nothing; 1: post it; 2: can't tell, so post nothing and tell the human. Every error is 2."""
    ref = _pr_ref(given[0]) if len(given) == 1 else None
    if not ref:
        print("athena open-prs check <owner/name#n|PR URL>", file=sys.stderr)
        return 2
    key = f"{ref[0]}#{ref[1]}".lower()
    try:
        found = json.loads(gh("pr", "view", str(ref[1]), "--repo", ref[0], "--json", FIELDS) or "null")
        if not isinstance(found, dict):
            raise GhError("gh found no PR")
        reviewed, at = reduce(found).get("teammate_reviewed_at") or "", posted().get(key)
        counts = at is not None and _posted_counts(at, reviewed)
    except Exception as exc:
        print(f"athena open-prs check: cannot tell whether {key}'s post still counts ({type(exc).__name__}: {exc})", file=sys.stderr)
        return 2
    print(json.dumps({"pr": key, "posted": at, "teammate_reviewed_at": reviewed or None, "counts": counts}, indent=2))
    return 0 if counts else 1


def _openprs(args):
    if args.action == "check":
        return _openprs_check(args.prs)
    target = store.path("open-prs-posted.json")
    if args.action == "add":
        if not config.get("open_prs_channel"):
            print("athena open-prs add: no open_prs_channel in config.json, so no post to record", file=sys.stderr)
            return 2
        keys = []
        for pr in args.prs:
            ref = _pr_ref(pr)
            if not ref:
                print(f"athena open-prs add: not a PR: {pr!r} (owner/name#n or its GitHub URL)", file=sys.stderr)
                return 2
            keys.append(f"{ref[0]}#{ref[1]}".lower())
        if not keys:
            print("athena open-prs add <owner/name#n|PR URL> ...", file=sys.stderr)
            return 2
        with store.locked("locks/open-prs.lock"):
            data = store.read_dict(target)
            for key in keys:
                data[key] = f"{time.time():.6f}"
            store.write_json(target, data, indent=2)
    print(json.dumps(posted(), indent=2))
    return 0


def commands():
    return {"pr": caps.Command("a worker's PR", _pr_cfg, _pr),
            "threads": caps.Command("a PR's unresolved review threads", _threads_cfg, _threads),
            "stack": caps.Command("the stacked-PR chains watch follows", _stack_cfg, _stack),
            "open-prs": caps.Command("the PRs posted for review", _openprs_cfg, _openprs)}
