"""One slot for heavy work across every session, and none while the Mac is short of room: builds and test runs took it down.

The guard, `athena hook heavy`: a PreToolUse hook on Bash that spawn puts in each Claude worker's settings, and relaunch and revive add
to an older worker's, never in HQ's. It refuses a compile, generate or test command not run through `athena heavy --`, and a
whole-suite run even when it is: a full-dashboard `vitest run` (12.6 GB) froze the Mac. It reads the line with the rules' own shell
reader (rules.py): each command after `;`, `&&`, `|`, in a subshell or under `bash -c`, past `cd x &&` and `NAME=value` in front, and
quoted words are not commands. Like the rules, it guards against mistakes: what a script runs inside isn't on the line.
"""
import json
import os
import re
import shlex
import subprocess
import sys
import time

from athena.caps import rules
from athena.kernel import budget, caps, store

SUMMARY = "run a heavy command in the one slot, when the Mac has room"
GAVE_UP = 75
POLL = 2.0
HOOK_ARG = "heavy"  # `athena hook heavy`: the guard's own entry in a worker's settings
RUNNERS = {"pnpm", "npm", "yarn", "npx", "pnpx", "bunx"}
TOOLS = {"vitest", "jest", "tsc", "gqlgen", "next", "turbo"}
SCRIPTS = re.compile(r"^(build|test|typecheck)([:._-].*)?$")  # a package script that builds, tests or type-checks
TESTS = re.compile(r"^test([:._-].*)?$")
GO_HEAVY = {"build", "test", "vet", "install"}
ASIDES = {"--version", "-v", "--help", "-h", "version", "help"}  # `vitest --version` runs nothing heavy
# Options that take the next word as their value, so that word is no path.
RUNNER_VALUES = {"--dir", "-C", "--filter", "-F", "--prefix", "--workspace", "-w", "--cwd", "--loglevel", "--package", "-p", "--reporter"}
VITEST_VALUES = {"--config", "-c", "--project", "--reporter", "--root", "-r", "--dir", "--pool", "-t", "--testNamePattern", "--shard",
                 "--environment", "--maxWorkers", "--minWorkers", "--mode", "--outputFile", "--testTimeout", "--retry", "--bail", "--exclude"}
JEST_VALUES = {"--config", "-c", "--projects", "--selectProjects", "--reporters", "--rootDir", "-t", "--testNamePattern", "--maxWorkers",
               "-w", "--shard", "--testPathIgnorePatterns", "--outputFile", "--testTimeout", "--env"}
GO_VALUES = {"-C", "-run", "-skip", "-bench", "-count", "-timeout", "-tags", "-o", "-p", "-parallel", "-coverprofile", "-covermode",
             "-coverpkg", "-cpu", "-ldflags", "-gcflags", "-mod", "-modfile", "-exec", "-benchtime", "-outputdir", "-fuzz", "-fuzztime"}
WRAPPER_VALUES = {"timeout": {"-s", "--signal", "-k", "--kill-after"}, "xargs": {"-n", "-I", "-P", "-L", "-s", "-d", "-E", "-a", "-J", "-R"},
                  "nice": {"-n"}, "time": set(), "nohup": set()}
_HEREDOC = re.compile(r"(?<!<)<<-?(?!<)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
SCOPED = "`athena heavy -- go test ./internal/foo`, `athena heavy -- pnpm --dir <app> exec vitest run features/a`"


def _without_heredocs(text) -> str:
    """The line with each heredoc's body left out: its words are a file's text, not commands."""
    kept, ends = [], []
    for row in text.split("\n"):
        if ends:
            if row.strip() == ends[0]:
                ends.pop(0)
            continue
        kept.append(row)
        ends += [m.group(2) for m in _HEREDOC.finditer(row)]
    return "\n".join(kept)


def _paths(args, values) -> list:
    """The positional words: what scopes a run to files or packages. An option's value is none, and `--` is skipped."""
    found, skip = [], False
    for word in args:
        if skip:
            skip = False
        elif word == "--":
            continue
        elif word.startswith("-"):
            skip = "=" not in word and word in values
        else:
            found.append(word)
    return found


def _peel(words) -> list:
    """Past what only runs the command after it: `timeout 60`, `xargs -n1`, `nice`, and the env and `cd` leads the rules know."""
    words = rules._strip_leads(words)
    while words and os.path.basename(words[0]) in WRAPPER_VALUES:
        program, at = os.path.basename(words[0]), 1
        while at < len(words) and words[at].startswith("-"):
            at += 2 if "=" not in words[at] and words[at] in WRAPPER_VALUES[program] else 1
        if program == "timeout" and at < len(words):
            at += 1  # the duration
        words = rules._strip_leads(words[at:])
    return words


def _tool(program, args) -> tuple:
    """(heavy, why it is a whole suite or ""), for one program and its arguments."""
    if program in RUNNERS:
        return _runner(program, args)
    if program == "go":
        return _go(args)
    if program not in TOOLS or (args and args[0] in ASIDES):
        return False, ""
    if program == "vitest":
        rest = args[1:] if args and args[0] in ("run", "watch", "dev", "related", "bench", "list") else args
        return True, "" if _paths(rest, VITEST_VALUES) else "vitest with no test paths runs every test file"
    if program == "jest":
        return True, "" if _paths(args, JEST_VALUES) else "jest with no test paths runs every test file"
    if program == "next":
        return args[:1] == ["build"], ""
    if program == "turbo":
        return bool(args) and (args[0] == "run" or bool(SCRIPTS.match(args[0]))), ""
    return True, ""  # tsc, gqlgen


def _script(name, extra) -> tuple:
    if not SCRIPTS.match(name or ""):
        return False, ""
    whole = TESTS.match(name) and not _paths(extra, VITEST_VALUES | JEST_VALUES | RUNNER_VALUES)  # `test --filter x` names no path
    return True, f"the `{name}` script with no test paths runs the package's whole suite" if whole else ""


def _runner(program, args) -> tuple:
    """pnpm, npm, yarn and the npx kind: a heavy script (`build`, `test`, `typecheck`, `run test:unit`), or a heavy tool through
    `exec`, `dlx` or by its own name. `-r` with no `--filter` runs it in every package."""
    at, recursive, filtered = 0, False, False
    while at < len(args) and args[at].startswith("-"):
        option = args[at].split("=", 1)[0]
        recursive = recursive or option in ("-r", "--recursive")
        filtered = filtered or option in ("--filter", "-F", "--workspace") or (program == "npm" and option == "-w")
        takes = "=" not in args[at] and option in RUNNER_VALUES and not (program == "pnpm" and option == "-w")
        at += 2 if takes else 1
    rest = args[at:]
    if program in ("npx", "pnpx", "bunx"):
        rest = ["exec"] + rest
    if not rest:
        return False, ""
    sub, more = rest[0], rest[1:]
    if program == "yarn" and sub == "workspace" and len(more) > 1:
        sub, more, filtered = more[1], more[2:], True
    if sub in ("exec", "dlx", "x"):
        more = rules._strip_leads(more[next((i for i, w in enumerate(more) if not w.startswith("-")), len(more)):])
        heavy, whole = _tool(os.path.basename(more[0]), more[1:]) if more else (False, "")
    elif sub in ("run", "run-script"):
        heavy, whole = _script(more[0], more[1:]) if more else (False, "")
    elif sub in ("t", "tst"):
        heavy, whole = _script("test", more)
    elif SCRIPTS.match(sub):
        heavy, whole = _script(sub, more)
    elif sub in TOOLS:
        heavy, whole = _tool(sub, more)  # `pnpm vitest run`, `yarn tsc`
    else:
        heavy, whole = False, ""
    if heavy and recursive and not filtered and not whole:
        whole = f"`{program} -r` with no --filter runs it in every package"
    return heavy, whole


def _go(args) -> tuple:
    at = 0
    while at < len(args) and args[at].startswith("-"):
        at += 2 if args[at] == "-C" else 1
    if at >= len(args):
        return False, ""
    sub, rest = args[at], args[at + 1:]
    if sub == "tool":
        return bool(rest) and "gqlgen" in rest[0], ""
    if sub == "run":
        return any("gqlgen" in word for word in rest), ""
    if sub not in GO_HEAVY:
        return False, ""
    every = [word for word in _paths(rest, GO_VALUES) if word == "..." or word.endswith("/...")]
    return True, f"`{every[0]}` is every package under it" if every else ""


def _inner(args) -> list:
    """The command `athena heavy` runs: after `--`, else after its own options."""
    if "--" in args:
        return args[args.index("--") + 1:]
    at = 0
    while at < len(args) and args[at].startswith("-"):
        at += 2 if args[at] == "--wait" else 1
    return args[at:]


def _shown(words) -> str:
    """The command as `athena heavy --` would take it: `NAME=value` in front needs `env`, as no shell reads it there."""
    text = shlex.join(words)
    return f"env {text}" if words and rules._ASSIGN.match(words[0]) else text


def _one(words, wrapped) -> str:
    original = words
    words = _peel(words)
    if not words:
        return ""
    program, args = os.path.basename(words[0]), words[1:]
    if program in rules.SHELLS and "-c" in args[:-1]:
        return _line(args[args.index("-c") + 1], wrapped)
    if program == "eval":
        return _line(" ".join(args), wrapped)
    if program == "athena" and args[:1] == ["heavy"]:
        inner = _inner(args[1:])
        return _one(inner, True) if inner else ""
    heavy, whole = _tool(program, args)
    if whole:
        return (f"`{_shown(original)}` is a whole-suite run: {whole}, and one froze the Mac at 12.6 GB. Scope it to the files or "
                f"packages you touched, through `athena heavy -- <cmd>` (say {SCOPED}). CI runs the full suite.")
    if heavy and not wrapped:
        return (f"`{_shown(original)}` compiles, generates or tests, so it goes through the one heavy slot: "
                f"`athena heavy -- {_shown(original)}`, scoped to the files or packages you touched. CI runs the full suite.")
    return ""


def _line(text, wrapped=False) -> str:
    for words in rules._words(_without_heredocs(str(text or ""))):
        why = _one(words, wrapped)
        if why:
            return why
    return ""


def refused(command) -> str:
    """Why the guard refuses this Bash command, or an empty string."""
    return _line(command)


def answer(event) -> dict:
    """The guard hook's reply to a PreToolUse event, or nothing."""
    if event.get("tool_name") != "Bash":
        return {}
    why = refused((event.get("tool_input") or {}).get("command"))
    if not why:
        return {}
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": f"athena heavy guard: {why}"}}


def settings_entry() -> dict:
    """The guard's PreToolUse entry for a worker's --settings file."""
    return {"matcher": "Bash", "hooks": [{"type": "command", "command": f'"{store.ROOT}/bin/athena" hook {HOOK_ARG}', "timeout": 5}]}


def _is_guard(entry) -> bool:
    hooks = entry.get("hooks") if isinstance(entry, dict) else None
    return isinstance(hooks, list) and any(isinstance(h, dict) and str(h.get("command") or "").endswith(f" hook {HOOK_ARG}") for h in hooks)


def add_guard(settings) -> bool:
    """The guard put in a settings dict, in place of any older copy of it. True if that changed anything."""
    hooks = settings.get("hooks") if isinstance(settings.get("hooks"), dict) else {}
    before = hooks.get("PreToolUse") if isinstance(hooks.get("PreToolUse"), list) else []
    after = [entry for entry in before if not _is_guard(entry)] + [settings_entry()]
    if after == before:
        return False
    settings["hooks"] = {**hooks, "PreToolUse": after}
    return True


def guard_settings(name) -> bool:
    """The guard added to worker `name`'s settings file, which a relaunch or revive starts it on again: a worker spawned before the
    guard gets it there. No file (a Pi worker has none) is left alone. True if the file changed."""
    if not store.valid_name(name):
        return False
    path = store.path("settings", f"{name}.json")
    settings = store.read_dict(path) if path.is_file() else {}
    if not settings or not add_guard(settings):
        return False
    store.write_text(path, json.dumps(settings, indent=2) + "\n")
    return True


def _configure(p):
    p.add_argument("--wait", type=float, default=1800.0, help="seconds to wait for the slot and for room")
    p.add_argument("command", nargs="+", help="the command, after --")


def _run(args):
    deadline = time.monotonic() + args.wait
    while True:
        short = budget.over()
        with store.locked("locks/heavy.lock", blocking=False) as free:
            if free and not short:
                try:
                    return subprocess.call(args.command)
                except OSError as exc:
                    print(f"athena: {args.command[0]} did not start: {exc}", file=sys.stderr)
                    return 127
        if time.monotonic() >= deadline:
            print(f"athena: gave up after {args.wait:.0f}s: {'; '.join(short) or 'another session has the heavy slot'}", file=sys.stderr)
            return GAVE_UP
        time.sleep(POLL)


def commands():
    return {"heavy": caps.Command(SUMMARY, _configure, _run)}
