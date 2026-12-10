# Commands

`athena --help` lists every command, and each has `--help`. This page covers the ones whose behaviour is more than their help line.

## `athena spawn --label "<2-4 words>"`

Spawn labels the worker's Rex window itself, as `<name> · <a few words>` (for example `plt-7863 · rule on session`); its
block keeps the bare name, by which athena checks it types into the right one. Nobody renames a worker's window by hand.

- **The words.** `--label` as written, else the `--title`'s first four words, lowercased, with the `--linear` id dropped
  (`--title "Session filter on Detections"` gives `session filter on detections`), else the branch's. They are kept in the
  ledger's spawn record as `window_words`.
- **Kept.** `athena relaunch` and a revive after a Rex restart leave the window labelled as before, and put the label back on
  one left bare. The watch's sessions tick gives any live worker's window that shows only its bare name its label back, said
  in one line (`window 'a' relabelled 'a · rule on session'`); a worker from before window labels gets the words of its title
  or branch. A label a person gave a window is theirs and stays; HQ's window is not touched.

## `athena spawn --no-pr`

For a worker whose work is complete without a PR by design: fork work HQ merges itself, research, a branch pushed for
someone else. The flag is kept in the ledger's spawn record as `no_pr: true`.

- **Its report.** The report gate takes its DONE or DONE_WITH_CONCERNS with no PR, even on GitHub (`athena report` and the
  Stop hook alike). Everything else still holds: `--verify "... -> pass"` at the worktree's HEAD, filed this turn. It never
  files BLOCKED to say its work is complete, so the watch rings HQ with `<w> report DONE` and `state ...->done`, never
  `->blocked`.
- **On the dash.** Once it has reported DONE or DONE_WITH_CONCERNS, and has not started on anything since, its row is under
  Ready for you, whether its Claude is still there or has exited: labelled `done, no PR` (or `done with concerns, no PR`),
  with a Done button beside Discuss and Reply. It is never under Needs you for being finished; a real BLOCKED or a
  permission prompt still is.
- **Done.** The button queues an answer for its worker (`option: retire`), and the row leaves the page while HQ has it
  (back, saying so, if HQ has not taken it up within 10 minutes). In `athena ask queue` it is an entry with `worker` and
  `option` `{"id": "retire", "label": "Done", "do": "retire"}`: HQ merges the worker's branch if it is not merged yet, then
  runs `athena retire <w>`.
- **A brief that says "no PR"** also lets a DONE go without one, as before; `--no-pr` says it in the ledger, where the dash
  reads it too.

## `athena spawn --agent pi`

A worker runs Claude Code unless HQ asks for Pi at spawn time:

```
athena spawn --agent pi --repo <path> --branch <branch> --name <name> --brief <file> --goal "<condition>" [--model <provider/id[:thinking]>] [--effort <level>]
```

- **Default.** `--agent` is `claude` everywhere. No config makes Pi the default, and HQ is always Claude.
- **Model.** With no `--model`, Pi runs its own configured default (its `settings.json`, never athena's `model`). A
  `--model` is passed to Pi's `--model` as written. `--effort` becomes Pi's `--thinking`; config `effort` is not used.
- **Refusals.** `--ultracode` is refused: ultracode and workflows are Claude Code's. A `pi` that isn't on PATH (config
  `rex.pi`, `ATHENA_PI`) is refused with that said. A Claude usage limit doesn't hold a Pi launch.
- **Launch.** Pi starts in the worker's own window and worktree as `pi --name <name> --session-id <id> --approve -e
  pi-extension/athena.ts --append-system-prompt prompts/worker-pi.md`. The conversation id is chosen at spawn and kept
  in the ledger as `pi_session`, and the launcher's environment carries what a Claude worker's `--settings` file
  carries: `ATHENA_STATE_DIR`, `ATHENA_BRIEF`, `ATHENA_HQ`, the gate, and this athena's `bin` first on PATH.
  `--approve` trusts the worktree's own Pi files for that run, as spawn marks a Claude worker's folder trusted.
- **Goal.** Pi has no `/goal`. Its goal goes to its inbox in words (`Your goal: <condition> Your brief is ...`), with
  the same clauses on the report and scope. Instead of SendMessage, it is told its report is how HQ hears from it.
- **The report gate.** `pi-extension/athena.ts` sends `athena hook` the events Claude Code's hooks send:
  `session_start` is SessionStart, `before_agent_start` is UserPromptSubmit, `agent_before_settle` is Stop,
  `session_shutdown` is SessionEnd, and a bash `tool_call` is PreToolUse. The gate's `block` at a Stop becomes one more
  turn carrying the gate's reason, so a Pi turn can't end without a report filed during it, as a Claude's can't. A run
  that ends with no Stop (aborted with Escape) sends an idle Notification. `rules.py` blocks the same git commands. The heavy
  guard (below) is not there: it is a Claude settings hook, so a Pi worker isn't held to `athena heavy`.
- **State.** Pi reports its own working, idle, done and blocked state to Rex (OSC 7501), which `agents.state` reads as
  it reads Claude's; a failed run (`error`) reads as idle. Pi sets its process title to `pi`, which hides its
  `--name`, so the extension writes `run/<name>.pi.json` with its pid, and a Pi counts as its worker's only under that
  pid. `athena status`, the board and the dashboard mark the row `[pi]`, and the watch tells its changes as it does a
  Claude's.
- **Messages.** `athena send <name> "<text>"` (and `nudge`, `amend`) write to `run/inbox/<name>/`. The extension reads
  it once a second and gives each message to Pi as the human's own words, as a follow-up while it works. Nothing is
  typed into Pi's editor. SendMessage doesn't reach Pi.
- **Elsewhere.** Retire asks Pi to quit through the inbox, then closes its window and kills it, as for Claude. Revive
  runs its launcher again, which brings back the same conversation (`--session-id`, no `--resume`). Doctor checks that
  its extension said hello. `athena progress` skips it, as there is no band without Claude's task tools. Flame has none
  of its time or tokens, as it reads Claude's transcripts. The usage-limit reader never reads its screen.

## `athena report`

A worker files its report with this, in its own session, instead of typing it into the chat:

```
athena report --status DONE|DONE_WITH_CONCERNS|IN_PROGRESS|BLOCKED|NEEDS_CONTEXT --verify "<command> -> pass|fail" \
  [--decision "<one short line>"]... [--concern "<one short line>"]... [--summary "<a sentence or two>"]
```

- **Who:** the worker named by `ATHENA_WORKER`, which spawn sets in the worker's environment. Anywhere else it refuses.
- **What it fills in:** `head` is the worktree's `git rev-parse HEAD` (the worktree on record in the ledger, else the current folder), and `pr` is the open PR for the worktree's branch, asked of `gh` only when `origin` is on GitHub. No open PR, or a repo off GitHub, leaves it empty. If `gh` cannot say, the PR is left empty and the command prints why.
- **What it writes:** the report, with the same fields a typed line had (`status`, `pr`, `head`, `verify`, `decisions`, `concerns`), goes into the worker's status file `workers/<name>.json` as `filed`, under the hook's own lock. `--summary` stands in for the worker's last words. Without it, the final chat message is the summary.
- **When it counts:** at the turn's Stop. The report gate takes in the report filed this turn and moves it to `report`, the field status, watch, review and the dash read. A turn with none filed is sent back, as before. A DONE or DONE_WITH_CONCERNS still needs `--verify "... -> pass"` at the worktree's HEAD, and a PR when the repo is on GitHub, unless the worker was spawned with `--no-pr` (above). Every Stop uses up what was filed, accepted or sent back, and so does a new prompt. A turn that is sent back, or that goes on after another Stop hook, needs a new filing.
- **Refusals:** a DONE the gate would refuse is not filed. The command prints the gate's reason and exits 1, so the worker can fix it and file again.
- **Output:** one line, `report filed: <STATUS> @ <head>, pr <url|none>, verify <...>`, which is what a goal evaluator reading the transcript sees.

**Typed lines still work.** A worker started before this command can still end its message with `ATHENA-REPORT {...}`. When nothing was filed this turn, the gate parses that line as it always has and writes it to the same `report` field. When both are there, the filed report wins. A worker whose settings, written at its spawn, have no permission rule for `athena report` would stop at a prompt running it, so when the gate sends its turn back it also shows that worker the typed line.

## `athena heavy -- <cmd>` and the heavy guard

`athena heavy [--wait SECONDS] -- <cmd>` runs a compile, generate or test command in the one heavy slot that all sessions share,
and only while the Mac has room. A full-dashboard `vitest run` (12.6 GB) froze the Mac, so every Claude worker also has a
**heavy guard**: a PreToolUse hook on Bash, `athena hook heavy` (`athena/caps/heavy.py`), that refuses two kinds of command.

- **Heavy work outside the slot.** It refuses vitest, jest, tsc, gqlgen (`go tool gqlgen`, `go run ...gqlgen`),
  `go build|test|vet|install`, a `build`, `test` or `typecheck` script run by pnpm, npm or yarn (with or without `run`),
  `turbo run` and `next build`, unless they run through `athena heavy --`.
- **Whole-suite runs, even through `athena heavy`.** It refuses `vitest` or `vitest run` with no test paths, jest with none,
  any `/...` Go pattern (`go test ./...`), a `test` script with no test paths (`--filter` or `--dir` alone still runs a whole
  package), and `pnpm -r` with no `--filter`. CI runs the full suite.

The refusal names the `athena heavy -- <cmd>` form to use and says to scope the run to the files or packages you touched,
such as `athena heavy -- go test ./internal/foo` or `athena heavy -- pnpm --dir <app> exec vitest run features/a`. When the
command starts with `NAME=value`, the suggested form adds `env`, because `athena heavy` runs no shell.

The guard reads each command on the line the way `rules.py` does: after `;`, `&&`, `|` or a newline, in a subshell, under
`bash -c` or `eval`, and past `cd x &&`, `NAME=value`, `env`, `timeout`, `xargs` and `nice`. Quoted words and heredoc
bodies are not commands, so `grep -r vitest .`, `git commit -m "go test ./..."` and `cat package.json` pass. Like the
rules, it guards against mistakes, not against a script that runs a build inside it.

- **Who has it.** `athena spawn` writes the guard into each Claude worker's settings file. `athena relaunch` and revive add
  it to an older worker's settings before starting it again, so a worker spawned before the guard has it once it is
  relaunched. HQ's settings never have it.
- **Pi workers don't have it.** Pi reads no Claude settings file. Its extension sends `athena hook` the git rules'
  PreToolUse, not the guard's, so a Pi worker follows the `athena heavy` rule from its brief alone.

## `athena brief check <brief> [--goal "<condition>"]`

Flags wording a goal evaluator could never call met. `--goal` also flags a goal that needs a SendMessage to succeed, and one that asks for a typed `ATHENA-REPORT` line, since a worker files its report with `athena report`. Exit 1 on any problem. `athena spawn` runs it, and `--skip-brief-check` overrides it.

## `athena flame index [--full] [--projects DIR] [--quiet]`, `athena flame status [--json]`

Reads Claude Code's transcripts into the index behind the dash's Flame page (`<state dir>/flame/index.sqlite`). Only the
bytes added since the last run are read. A line of a shape it doesn't know is skipped and counted, and a file that fails is
tried again next run. `--full` reads everything again in one transaction, so the page shows the old index until the new one
is whole. One index runs at a time: a second one prints `an index is already running` and exits 0. You rarely need to run
it: opening the Flame page updates an index more than 5 minutes old in the background. `status` prints the index's size, what
it covers and its last run. [flame.md](flame.md) has the design.

## `athena hq history | show N | browse | resume N`

Every past HQ conversation, kept in the state dir as what was said, past rotations and past Claude Code's 30-day transcript
cleanup. Numbers count back from now: 0 is the running HQ, 1 the one before it; a session id, or its start, works too.

- `athena hq history` lists them: when each started, how long it ran, how many times you spoke, and your first words in it.
  `--grep WORDS` searches every one instead, a line per turn that holds them.
- `athena hq show N` prints one as Markdown, your turns and HQ's. `--grep WORDS` keeps only the turns that hold them.
- `athena hq browse` reads them in this terminal: the list on the left, the picked conversation on the right, drawn as
  Claude Code draws one, with links and `[Image #n]` clickable. Up and down pick one, right or Tab moves into it to scroll
  (the wheel scrolls too), `[` and `]` pick the one before or after from anywhere, `/` searches every conversation and
  opens each at its first hit, `n` and `N` step through the hits, `m` unfolds tool calls and messages, `h` hides them,
  `R` resumes it, `q` quits. It keeps a window of its own, `hq history`,
  right after HQ's in HQ's Rex session: HQ's start and every rotation open it again if it was closed, without bringing it
  forward (set config `hq_history_window` to `false` to stop that). `--window` opens it, or brings it forward.
- `athena hq resume N` opens the full conversation, tools and all, forked into a new window of HQ's session, so the old
  one is never written to. Only while Claude Code still keeps its transcript.

`--messages` adds what the watch, workers and doctor sent HQ. The dashboard's **HQ history** page (`/hq`) shows the same,
with search. The first listing copies every HQ transcript still on disk, so conversations from before this are there too.

## `athena relaunch <worker>... | hq | --all [--if-idle]`

Restarts a live worker, or HQ, in place: on its own conversation, with its own flags, in its own Rex window. A routing switch
needs it (router-watch hands athena's sessions to `athena relaunch --if-idle`), and it does what revive does after a Rex restart,
with revive's own launch-script code.

- **Order.** The names given, each once, HQ last. `--all` is every live worker with a block that revive would bring back, then HQ.
  One at a time: each new Claude gets up to a minute to come up before the next starts.
- **Steps.** Once it is quiet: its launch script `run/<name>.sh` made to `--resume` its conversation; a new block split from the
  old one, in the same window, waiting; `/exit` in the old one; then the go (`run/<name>.relaunch-go`), on which the new block
  runs the script. The new block goes on record (a ledger `update` with `block`, `window`, `space`; for HQ, `hq.json` with
  its `session` too) before the old block closes, so `status`, `screen` and the watch follow it. The new block opens before
  the old Claude exits because a Claude can be its block's own program, whose exit ends the block and, with it, its window.
  A worker's window keeps its `<name> · <words>` label (one left bare gets it back); a new window carries it too.
- **Busy.** A turn is never cut. Mid-turn, blocked, typed into or with background work: `--if-idle` skips it and says so (exit
  3); without it, it gets 120s to go quiet, then is skipped. A Claude stuck retrying a refused connection counts as idle: it is
  interrupted, relaunched, and told to carry on. Quiet is asked again just before `/exit`; while nothing was sent, a busy one
  keeps its block and the waiting one closes.
- **No Claude on record.** It goes ahead only when none runs at all: no Claude by its `--name` in `ps`, and its block reporting
  no program state. A stale pid file with its Claude still running is skipped, so a second Claude never resumes the same
  conversation.
- **Cut short.** `/exit` counts as sent only once it is seen to leave the box (or the Claude ends); still in the box after three
  Enters, it is cleared and the run skips. Once sent, what counts is the Claude ending, however long it takes (up to ten
  minutes more), and a SIGTERM, SIGHUP or ^C waits until the new block is on record. A Claude still running after that leaves
  the new block on record, waiting with its keep file (`run/<name>.relaunch-keep`), so it never gives up. A waiting block also
  starts the launch script by itself once the old Claude has been gone 30s with no go, so a relaunch that dies midway never
  leaves a worker with no Claude, which the watch would retire.
- **Records.** Each one's record is read again at its turn, so one retired meanwhile is refused. A name that isn't a worker
  fails alone, and the rest of the run goes on.
- **HQ.** `run/athena.pid` is written by the launch script and `hq-start.json` by the new Claude's SessionStart hook; the
  line says so when they do not agree after a few seconds. HQ then gets its session-start routine, as after a revive. Run from
  inside a session it relaunches (HQ's own Bash), it detaches first and logs to `logs/relaunch.log`.
- **Exit code.** 0 all relaunched, 3 some skipped, 1 some refused (retired, no conversation, a launch script that is not its
  Claude's launch, a block labelled for someone else).
