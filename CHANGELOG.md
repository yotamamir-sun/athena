# Changelog

## 1.0.3

- **Workers are named for what their ticket is.** HQ names a new worker with one to three lowercase words from its
  ticket's title (`context-engine`, `toolbar-icons`), not its Linear id: unique among live workers, never starting with
  `rex-`. The Linear id stays in `--linear`, the brief's heading and the PR title. Nothing reads a ticket from a worker's
  name any more: the dashboard no longer shows a worker's name, uppercased, as a row's ticket, and a window's label keeps
  a title word that matches the name.
- **A rotated HQ comes back in its own block.** `athena hq rotate` starts the fresh HQ in the block the old one ran in,
  so the old conversation stays above it to scroll back to. HQ's block runs a relay (`run/<hq>.relay.sh`) that starts
  HQ again only when a rotation armed it; with nothing armed it ends with its Claude, so a `/exit` by hand ends HQ as
  before. When the relay or the block is gone, rotation opens a new window in HQ's session, as before. The first
  rotation after installing 1.0.3 still opens a new window, since the HQ already running was started without a relay
  (so does the first after a Rex restart revives HQ); the rotation after it stays in the block. See `ARCHITECTURE.md`.

## 1.0.2

- **A hung gh or Slack call no longer stalls the watch.** Each call is bounded on the wall clock (gh 30 s, a Slack call 30 s,
  a Slack pass 60 s), so a battery sleep can't stretch it; past it the call is killed, one line logged, its item skipped for
  the round, and the loop goes on. A dropped Slack read (`IncompleteRead`) is retried quietly, and a `watch error` wakes HQ
  only once it keeps failing. `doctor has not reported` no longer counts the time the Mac slept. See `docs/watch.md`.
- **Working and Waiting.** In flight splits in two on the dashboard: **Working** holds only what a live worker runs right
  now (working, or working in the background), with its latest one-line status; **Waiting** holds the rest, each row saying
  what it waits on: a teammate's review, the merge queue, "#n merging", a colleague, CI, athena, a decision of yours
  snoozed until a time, or "a worker, idle", flagged, since HQ usually owes that worker a nudge. An all-idle fleet no longer
  looks busy. Both headings carry counts. See ARCHITECTURE.md, the dashboard.
- **Tickets view.** The dashboard's **Tickets** page (`/tickets`, in its header) lists each ticket athena tracks, with a
  line per PR (draft, open, merged or closed; an open one with Awaiting review's status split, a stacked one saying
  "waits on #n") and per branch that has no PR yet. A ticket is a Linear id from a worker's `--linear`, a Linear link in an
  item, a PR title that starts with one (`PLT-1234: ...`, `[PLT-1234] ...`), or a branch or text naming one of a team
  prefix athena already knows; athena's own workers have none. Selecting a ticket opens the main screen filtered to its
  items, PR rows and worker row, under a chip that clears it (`/?ticket=PLT-1234`). No Linear or GitHub call: only what
  athena already records.
- **Push anything in your own fork.** `push_unguarded_repos` in `config.json` lists local repo paths (empty by
  default) where the git guard lets any push through, `main` and force pushes included, so HQ can push the merged main
  to the human's own athena fork. The repo is the hook's `cwd` or a `git -C <path>` on the line; every other repo keeps
  the default-branch and force-push refusals. See ARCHITECTURE.md, Rules.
- **Send buttons on the row.** A PR waiting on the human to send it (no reviewer requested; approved in a repo athena
  merges) shows **Review + post** (`review-post`: HQ requests the repo's reviewer team and posts it in #open-prs, always
  together) and **Auto-merge** (`auto-merge`, at the head the page showed: HQ marks it ready and turns on auto-merge) on
  its row. Either can go first and the other stays: Review + post until the PR is posted or has a reviewer requested,
  Auto-merge until GitHub shows it on, on its Awaiting review row too. Where no `open_prs_channel` is set, the button is
  **Request reviewers** (`request-review`) instead, and promises no post. Post to #open-prs is gone from the page; its
  queued entries still read. A decision with no rec shows its options (at most two) on its row.
- **Awaiting review as rows.** Each PR waiting on a teammate's review has its own full row under Awaiting review, laid
  out as In flight's (name, title, worker or item, ticket, age, Re-check and Dismiss), instead of a pill. No more "+n"
  stacks: a PR stacked on another open one says "waits on #n" on its own row. Under its label line each row splits where
  the PR stands: reviewers requested, posted in #open-prs, auto-merge, merge queue, approvals and changes requested,
  checks.
- **Several stacks per repo.** `athena stack set` replaces only the chains that share a PR with the new one, so a repo
  holds as many chains as it has stacks; `athena stack clear <repo> <pr>` drops just the chain holding that PR. A
  `stack.json` with one chain per repo reads as before. A PR whose registered prerequisite is still open is never in
  Needs you: it shows in In flight, saying "waits on #n".

## 1.0.1
- **Rex.app.** Rex renamed its app to Rex.app; athena finds it again (falls back to Rex Beta.app).
- **Retire after a squash merge.** `athena retire <w>` no longer needs `--force` for a worker whose PR was squash-merged:
  when its branch reads as unpushed, retire asks `gh` for the branch's PR, and a PR merged into the default branch at the
  worktree's very head counts as saved (`w retired; its commits are saved, merged as <sha> in #<n>`). A commit made after
  the merge still refuses, and is named; so does a rewritten head, and anything uncommitted or git-ignored, as before. The
  head is still backed up under `refs/athena-backup/<w>/`. See `docs/workspaces.md`.
- **Quiet watch.** What athena says to HQ (the watch's wakes, doctor's rotation ask, HQ's routine and a rotated or
  revived HQ's first prompt) goes to HQ's cross-session inbox, a dim `› Message from @athena-watch: …` line, instead of
  being typed into its input box. A half-typed prompt stays put, and a busy HQ reads it between tool calls. Typing stays
  the fallback when the inbox can't be reached, and `athena doctor` says which route is in use (`hq-delivery`). An HQ
  started before this release types until its next start. See `docs/watch.md`.
- **Pi workers.** `athena spawn --agent pi` launches a worker that runs Pi instead of Claude Code, on Pi's own default
  model (DeepSeek, say) unless `--model` names one, which is passed as written. Claude stays the default everywhere,
  and HQ is always Claude. athena's Pi extension (`pi-extension/athena.ts`, loaded per launch with `-e`, never installed)
  sends the same hook events, so a Pi turn is held to a filed report like a Claude's, and the git rules hold. HQ
  messages a Pi worker with `athena send`, through its inbox. Status, the watch, the board and the dashboard show it,
  marked `[pi]`. Retire, revive, doctor and review handle it, and progress, flame and the usage-limit reader skip it.
  `--agent pi --ultracode` is refused, and so is a `pi` that isn't on PATH. `scripts/pi-proof.sh` runs one on a
  private Rex server. See `docs/commands.md`.

## 1.0.0

The first release of athena on Rex, which replaces the herdr athena.

- **Workers in Rex.** One Rex session per repo and a window per worker, named for its ticket. Rex keeps the sessions:
  quitting athena stops none of them.
- **Install, update, uninstall.** `bin/athena install --services` from a checkout installs athena and its background
  jobs. `athena update` brings the newest release beside the running one and keeps it only if doctor finds nothing
  newly broken, rolling back otherwise; `athena install --rollback` goes back by hand. `athena --version` says which
  runs, and `athena doctor` says when a newer one is out.
- **Upgrade from the herdr athena.** `scripts/upgrade-from-herdr.py run` (with `--dry-run` to look first) moves the
  state, the jobs, the command and the plugin over, and `rollback` goes back. See `docs/upgrade-from-herdr.md`.
- **Fixes.** `athena hq` run in HQ's own pane after a Rex restore no longer leaves `hq.json` naming the closed pane.
  The rest are in `docs/release-review.md`.
