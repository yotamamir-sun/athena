# The watch

`athena watch` is the long-running loop that turns state changes into lines and wakes HQ for the ones that matter
(`athena/caps/watch.py`; HQ's side is the line table in `plugin/skills/athena/SKILL.md` §3). This page covers
acting when the human closes a worker's window in Rex, the AI reviewers' threads on followed PRs, PRs the merge queue drops, the CI doorbell on main, lines
held while HQ is busy, and how the Slack doorbell reads a conversation.

## A worker's window closed in Rex

### What happens

Each worker lives in a window named for it in its repo's Rex session. When the human closes that window (or its only pane, which
closes the window with it), the watch acts within a few seconds, instead of HQ finding out later from a `<w> state ...->exited` or
`<w> gone from the ledger` line:

1. **It retires the worker the safe way**, through the ordinary `athena retire <w>`, never `--force`. Its head is backed up under
   `refs/athena-backup/<w>/`, its branch is kept, and a clean worktree is removed.
2. **Unsaved work is never dropped.** If the worktree holds uncommitted, unpushed or git-ignored work, retire refuses, as it always
   does, after it has backed up the head. Nothing is deleted: the worktree stays, the worker stays in the ledger marked
   `closed_by_human: unsaved work` (`athena status` shows `closed-by-human (unsaved work)` as its detail), and a later
   `athena retire <w>` works on it as usual once the work is saved.
3. **Its items turn to the human.** Each open `request` or `promise` item whose only owner is that worker gets the timeline note
   `worker window closed in Rex` and `next: you`. Nothing is resolved. Decision items, items shared with other workers, and anything
   linked to a PR stay as they are: PR rows are derived anyway.
4. **HQ gets one line**, as a wake:
   - `<w> closed in Rex · retired`
   - `<w> closed in Rex · unsaved work kept`
   - `<w> closed in Rex · retire failed`: retire refused for another reason; or the worker's Claude was still running a minute after
     its window closed, or Rex or `ps` could not say for a minute whether its block and Claude were gone. Then nothing is retired:
     a worker whose Claude may be alive is never stopped. Look with `athena status`.

   That worker's `->exited` and `gone from the ledger` lines that follow are not sent; they go to `logs/watch-suppressed.log`.

### What does nothing

- **Closing a whole session.** Rex says only that its blocks closed and the session went, not that a window closed. As a second
  guard, a window close whose repo session is gone by the time the watch looks, while athena still lists that session in
  `run/repo-sessions.json`, is taken as part of a session kill (a session athena closes itself, once its last window went, it
  forgets first). Its workers are left as they are, and the usual `->exited` lines follow.
- **HQ's own window**, and **any window that is not a live worker's** (a pane the human opened, an old worker's).
- **A worker's pane moved to another window**: its old window closes, but its block, and its Claude, live on.
- **Athena's own closes**: retire closing a window, a failed launch cleaning up. The worker is retiring or failed by then, or was
  while the window closed: a retire that closed the block and then failed takes its mark off, and the ledger still says when.

### How it hears

The watch follows Rex's event stream (`rex events --all --json`, never starting a server) on a thread of its own, and acts on
`window_closed` events only. A close is matched to a worker through the ledger: the live worker whose recorded session and window are
the closed one's, and whose block is gone. The loop wakes from its nap as soon as a close arrives, waits a second so a session kill
can show itself, waits for the worker's Claude to exit, and then retires it. While a close waits, that worker's snapshot stays as it
was, so if the close is dropped after all (a session kill) its exit is still told as `->exited`. Only Rex saying the block is not there
counts as gone; an error that says nothing holds the close, and a minute of them gives up with the line above.

Each close is kept in `run/closes.json` until its line is out: which worker it is, when its retire started, and what came of it. What it
decided (retire, or give up) is saved with the start. A watch killed before a retire finishes runs it again on restart (retire is made
to be run again), and only a retire: a give-up is never turned into one. One killed after tells the line then. The worker's ledger mark, `closed_by_human` (`retired`, `unsaved work` or `retire failed`), is written only once the outcome is
known, and its items turn then. What retire prints goes to the suppressed log, never onto the watch's own output. If the stream
drops (a Rex restart), the watch reconnects with a growing pause; a close missed while nobody listened is told the old way, as
`->exited`. Stopping the watch ends the stream's `rex events` process too.

## AI reviewers' threads on followed PRs

By default, every review thread an AI reviewer (a bot) starts on a PR athena follows is replied to and
resolved, by the owning worker or by HQ, without asking. A bot's inline thread changes neither `reviewDecision` nor the PR's comment
count, so the watch reads the threads themselves (`athena/caps/follow.py`, `bot_threads`).

Every two minutes, on the follow fetch's own thread, each open PR athena follows has its unresolved review threads read (GraphQL
`reviewThreads`, the query `athena threads` runs): a live worker's PR, a stacked PR, and a retired worker's PR while it is open
(for two weeks). A thread counts when its first comment's author is a bot: GitHub's `Bot` type, a `[bot]` login, the logins in `BOTS`
(`prs.py`) or config `rex.bots`. A person's thread never counts. The ids of each PR's open bot threads are kept in `run/follow.json`
(`bot_threads`), so a thread rings once; a PR no longer followed is forgotten, and a read GitHub fails keeps what was known.

Lines, as wakes:

- `<w> bot threads +N #<n>`: N new unresolved bot threads on live worker `<w>`'s PR `#<n>`.
- `<owner/repo>#<n> bot threads +N`: the same on a followed PR no live worker owns (stacked, or a retired worker's).
- The same line once more, N then the count still open, when a bot thread is still unresolved 30 minutes (`BOT_REMIND`) after HQ's
  review passed at the PR's head (`athena review <w> pass`).

Each line carries the new thread ids as its key, so two new threads within ten minutes both ring. A bot's top-level comment or review
body alone is still not sent: the quiet line `<w> bot comments #<n>` goes to `logs/watch-suppressed.log` with its reason.

## Expected bot status messages

Some bots post on a worker's PR in a way that only reports an expected status. They are not review comments, and they should not
wake HQ. gh gives these bots' logins without `[bot]`, so `<w> review comments +N` used to count them as a person's comment.
Each one is listed by its author and the text its body opens with, and the list is kept in one place, `athena/caps/prs.py`:

- `STATUS_COMMENTS`: `sun-merge-queue` with a body opening `<!-- merge-queue -->`, the bot merge queue's status comment
  ("In merge queue group ... build is running", "Not in the queue yet: not approved", "Merged"). A drop from the queue is
  already told by its own `left queue` line, below.
- `AUTO_APPROVALS`: `github-actions` with an APPROVED review opening `Auto-approved by low-complexity-auto-approve`, the
  low-complexity auto-approver. Its approval is given again after every push.

A new status comment is not counted in `review comments +N`. If it is the only new comment, the quiet line
`<w> bot status #<n>` goes to `logs/watch-suppressed.log` with the bot and the reason. If the PR turns `APPROVED` and every
approval new since the last fetch is a listed auto-approver's, `<w> review APPROVED` is quiet too and is logged the same way.

Anything that does not match a listed shape is handled as before. These still ring:

- a person's comment, even one that quotes the marker;
- a comment from another bot that rings today, whether or not it carries the marker;
- a merge-queue comment without its marker, or with the marker anywhere but at the start;
- a person's approval, alone or given at the same time as the auto-approver's;
- a `github-actions` approval with any other body;
- an `APPROVED` decision that no new approval explains.

To quiet another expected message, add its login, opening text and reason to the matching list. A bot's inline review threads
are not affected by these lists: they ring as `bot threads`, above.

## A followed PR the merge queue drops

The bot merge queue (merge-queue.ops.sun.security) drops a PR when a required check fails on its rebase, when the rebase conflicts,
or for another reason, and then waits for a new push or a press of Requeue on its page. Nothing put a dropped PR back before: #11933
sat out of the queue with every later head green. The watch now notices a drop on any open PR athena follows (a live worker's, a
stacked one, a retired worker's while open) in the repos of config `queue_repos` (default `["sun-security/platform"]`, `[]` turns it
off), and requeues it by itself when the drop was a flake (`queue_drops` in `athena/caps/follow.py`).

**How it reads a drop.** Each follow fetch (every two minutes) looks at the `merge-queue` commit status on the PR's head, which goes
pending with `Left the merge queue: <reason>` (or `Not in the merge queue: <reason>`, such as a conflict with the base branch). gh's `statusCheckRollup` leaves the description out, so the REST combined status
(`repos/<owner/repo>/commits/<head>/status`) is read, once each time the status changes. Before a drop counts, `compare/<base>...<head>`
must show the head is not on its base (`ahead_by` above 0): the queue can merge a PR and GitHub still show it Closed. A merged PR, one
still in the queue or not yet queued, and a closed one are never told.

**When a PR counts as queued.** A PR is in a merge queue, and so never the human's move, when GitHub's own queue holds it
(`isInMergeQueue`), or when its `merge-queue` status is pending and its text, read the same REST way (`prs.with_queue`, once per head
and status change, kept in `run/queue-text.json`), says `Position <n> of <m> in the merge queue`. A pending status with any other
text, or none known, is not queued: the status stays pending after a drop.

**What it does.** For a drop because `a required check failed` on a PR approved with auto-merge on, it runs the pr-ci skill's one-shot
verdict on the same head (`python3 ~/.claude/skills/pr-ci/pr_ci.py <n> --repo <owner/repo> --sha <head>`). `READY` means the failure
was on the queue's rebase and the head is green: it presses Requeue with `pr_ci.py <n> --repo <owner/repo> --requeue`, at most twice
per head (`QUEUE_REQUEUES`). `PENDING` waits and asks again each fetch. The script is run by the watch's own process (the `athena
watch` service, on its follow fetch's thread), not by a Claude, so no Claude permission applies to it. Each drop, requeue count and
head is kept in `run/requeues.json`, every PR's record carried from fetch to fetch and written again right after each requeue, so a
restart never presses twice; a new head starts its own count, and a record unseen for two weeks is dropped. The watch never pushes, reruns, merges or touches auto-merge.

Lines, `<who>` being the live worker or, with none, `<owner/repo>#<n>`:

- `<who> left queue #<n>: requeued 1 of 2` (or `2 of 2`), routine: in the watch log, not sent to HQ. The pr-ci output goes to
  `logs/watch-suppressed.log`.
- `<who> left queue #<n>: required check failed · waiting for green`, routine: the head's checks are still running.
- `<who> left queue #<n>: <why>`, a wake, once per drop, for every drop that is not a flake it can requeue:
  - `conflict`: the queue said conflict, or pr-ci says the head is `DIRTY`. Rebase, never requeue.
  - `another reason`: any other drop (a stall, say); the queue's own text is in the suppressed log, never in the line.
  - `required check failed · still failing`: pr-ci says `FAILING` on the head: a real failure, or a flake to rerun first.
  - `required check failed · dropped again after 2 requeues`: a third drop on the same head.
  - `required check failed · not green after an hour`: the head did not turn `READY` within an hour (`QUEUE_WAIT`), or pr-ci
    could not be run or gave no verdict all that time. Its verdict is read from its `VERDICT <word>` line, never its exit code
    alone: a crash inside it (GitHub down) exits 1 too, and is asked again next fetch rather than told as a failure.
  - `required check failed · not set to merge`: the PR is not approved with auto-merge on, so it is not the watch's to put back.
  - `required check failed · pr-ci <VERDICT>`: any other verdict (`NO-CHECKS`, `UNKNOWN-EXTERNAL`).
  - `requeue failed` (`· not blocked`, `· not registered`, `· queue page unreachable`): `--requeue` exited 9 (`REQUEUE-FAILED`)
    or did not finish. The page is VPN-only: unreachable means reconnect Netbird. Its full output is in the suppressed log.

## The CI doorbell on main: only our own commits

`<repo> main ci failed <workflow> <run-id>` covers the repos with a live worker plus config `ci_repos`
(`athena/caps/follow.py`), and it counts a failed run on a repo's default branch only when the run is ours (`is_ours`). That means
the run's head commit was authored or committed by the human's GitHub account (`gh api user`) or under one of their emails (the
account's verified emails, and git's `user.email` in each followed checkout, so a push under an email GitHub links to no login
counts), or it is the merge of a PR that
account opened or that came from an athena worker's branch (any branch in the ledger or in retired workers' history). A scheduled
run is never ours, and a dispatched run is ours only when that account dispatched it. Everything else, other people's merges and
pushes included, opens no incident in `ci-failed.json`, does not turn the lights red (they read those incidents), and goes to
`logs/watch-suppressed.log` with the reason `not our commit`. An incident already open for a run that is not ours is closed on the
next fetch, without a `recovered` line. Each commit is asked about once, and the answer is kept for that sha. When GitHub can't
say, nothing is recorded and the next fetch asks again. On a repo's first sight, the failure's incident opens unconfirmed, so it
stays red until GitHub says. A commit or run GitHub has none of (404) is not ours, and is logged once. There is no setting to watch every failure on main again: that was the old
default, removed as a bad one.

## How a wake reaches HQ

A wake goes to HQ as a cross-session message, the way workers' SendMessage reports arrive (`athena/kernel/inbox.py`). It goes into
HQ's own inbox socket, never into the human's input box. HQ shows it as one dim line, `› Message from @athena-watch: athena watch
HH:MM: … (ctrl+o to expand)`. An idle HQ starts a turn with it, a busy one reads it between tool calls, and anything the human has
half typed in the box stays there, unsent. Doctor's rotation ask (from `athena-doctor`), HQ's routine and a rotated HQ's first
prompt (`athena hq`, revive and `athena hq rotate`, from `athena-cli`) go the same way.

- **Where the inbox is.** Claude Code gives each session a Unix socket and passes its path to hooks as
  `CLAUDE_CODE_MESSAGING_SOCKET`. HQ's SessionStart hook writes it to `hq-start.json` with the pid of HQ's Claude.
- **When it is used.** Only while that pid is still HQ's running, named Claude, and the socket is that Claude's own (Claude Code
  names it `<pid>.sock`). A socket an earlier HQ wrote down is never used, nor a dead HQ's socket under a reused pid, nor another
  Claude's that ran HQ's hook.
- **Why HQ takes it.** HQ's own `--settings` set `crossSessionInbound` to `accept`. A sender with no permission mode of its own (athena
  is no Claude session) is delivered, not held for the human's approval.
- **The fallback.** When the inbox can't be reached (no socket on record, an HQ started before this release, a socket that
  refuses), the wake is typed as before. It goes in only while HQ is idle with an empty input box, and until then its lines are
  held, in `run/watch-state.json`, across restarts too. Each held line is logged once to `logs/watch-suppressed.log` as `HQ busy,
  held`. A held `slack-new` for a DM or group DM is urgent: it goes into athena's own inbox (`run/inbox.jsonl`, `athena watch
  --inbox`) at once, so HQ can see it mid-turn. It is still sent when HQ goes idle, and not written there a second time.

`athena doctor` says which route the next notice takes, in its `hq-delivery` line: `to HQ's inbox at <socket>`, or `falling back to
typing: <why>`. Falling back is no failure, since typing still delivers.

## How the Slack doorbell reads a conversation

Each pass reads up to 40 conversations in turn (`athena/caps/slack.py`). One conversation is read newest first, 100 messages a page,
back to its cursor (`seen` in `slack-rex.json`): one call when fewer than 100 messages came since, at most 20 pages. It never passes
Slack's `oldest`: given without `latest`, Slack answers with the oldest page after it, so a conversation with more than 100 messages
in seven days never showed its newest ones and its cursor stuck. The first page, at least the newest 100
messages, is where threads' parents within seven days are found. A conversation more than a page behind its cursor catches up in one
line, `slack-new <id> <n>`, `n` its real count with its threads' new replies in it, rather than a line per thread.

What the human sent through an app is not the human: a message from their account that carries an `app_id`, as HQ's sends through
the Claude connector do (a typed one never has one), does not mark the DM active, so a reply to it rings at once.

What the human already read in Slack does not ring: a conversation with something new costs one `conversations.info` call for its
`last_read`, and a thread's replies are checked against its parent's `last_read` in the `conversations.replies` already read (else in
`conversations.history`); a message or reply at or before it is not counted. Without a cursor (a failed call, or no field) it rings
as before, and says why once in `logs/watch-suppressed.log`; a cursor at or past an app post of the human's in the same read (HQ's
send may have moved it) is not trusted either, and rings as before. A message or reply whose text addresses Claude or athena (the word
`claude` or `athena`, any case, or a mention of the Claude app's user, config `slack_claude_user`) rings whether the human read it or not, as HQ must
answer it; the text is only matched in memory, and nothing of it is kept or logged.

## When GitHub or Slack hangs

Every call the watch makes to gh or Slack has a bound on the wall clock: 30 s for one `gh` (`prs.GH_TIMEOUT`, through
`world.run`), 30 s for one Slack call and 60 s for a Slack pass (`slack.CALL_TIMEOUT`, `slack.READ_LIMIT`). Python's own
timeouts count only time the Mac is awake, so on battery sleep, with dark wakes of a few seconds, a "30 s" call ran on for
minutes. Past its bound a `gh` is killed, and a Slack call is left on a thread of its own with its
answer dropped. Each logs one line in `logs/watch-suppressed.log` (`gh pr view 41 timed out after 30s: killed, skipped this
round`, `slack conversations.history timed out: ...`), the item is skipped for that round, and the loop goes on. A Slack pass that
times out stops where it is, as at a rate limit: what it read still rings, and a conversation it didn't finish keeps its cursor.

A Slack read that broke off (`IncompleteRead`, a reset, a 5xx) is tried twice more within the pass; then that conversation waits
for the next pass, or, when it was the pass's first calls, the doorbell backs off as any outage does, logged and not told. Only a read still breaking off three polls running wakes HQ, once: `watch error slack IncompleteRead`; an offline Mac stays
silent. Any part of the watch that raises is logged each time and told once, at its third failure with
none more than five minutes after the last; a quiet five minutes starts the count again. A Slack call that times out counts as
a failed poll too, and backs off the same way, so the doctor's `slack` check goes stale.

`doctor has not reported for <n> min` leaves out the time the Mac slept: doctor writes how long the Mac has slept since boot
into `health.json` (`slept`), and the watch takes the sleep since then off doctor's age. A doctor down while the Mac is awake
is still told. Doctor itself calls neither gh nor Slack: its `github` and `slack` checks read what the watch's fetches wrote.
