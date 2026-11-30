"""The standing orders a machine can check, in a pre-tool hook. It reads a command line as a shell would: each command of it, after `&&`, on a
later line, in a subshell or under `bash -c`, and quoted words are not commands. Deny rules in a profile only match how a line starts.
It guards against mistakes, and it is no sandbox: what a script does inside isn't on the line. Kills are the signal sandbox's
(kernel/sandbox.py); launchd, power and builds are the human's own settings, as in the old athena. A push in a repo that config.json
lists in `push_unguarded_repos` (the human's own fork, say) goes through whatever it pushes: the repo is the event's cwd, or the
`git -C` on the line.
"""
import os
import re
import shlex

from athena.kernel import caps, config, lab

SUMMARY = "the standing orders a machine can check, held in a hook"
SEPARATORS = {";", "&", "&&", "|", "||", "(", ")", "\n", ";;", "|&"}
LEADS = {"sudo", "env", "nohup", "time", "exec", "command", "then", "do", "else", "elif", "if", "while", "until", "!", "{", "}", "nice", "caffeinate"}
SHELLS = {"sh", "bash", "zsh", "dash"}
MOVES = {"cd", "pushd", "popd"}
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _words(line) -> list:
    """Each command of the line, as a list of words. A line a shell couldn't read either, as with a heredoc, is taken word by word per line."""
    lexer = shlex.shlex(line.replace("`", " ; "), posix=True, punctuation_chars="();&|\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        tokens = []
        for row in line.splitlines():
            tokens += row.split() + ["\n"]
    commands, current = [], []
    for token in tokens:
        if token in SEPARATORS or set(token) <= set("();&|\n"):
            if current:
                commands.append(current)
            current = []
        else:
            current.append(token)
    return commands + ([current] if current else [])


def _strip_leads(words) -> list:
    at = 0
    while at < len(words) and (words[at] in LEADS or _ASSIGN.match(words[at])):
        at += 1
    return words[at:]


def _unguarded() -> list:
    """The repos config.json lets push anything. A config that can't be read lets nothing through."""
    try:
        listed = config.get("push_unguarded_repos")
    except (lab.Refused, OSError, ValueError):
        return []
    return [os.path.expanduser(str(path)) for path in listed if path] if isinstance(listed, list) else []


def _git(args, cwd="") -> str:
    """`cwd` None: the line points git elsewhere (GIT_DIR, say), so no repo is known and none is exempt."""
    at, where = 0, cwd
    while at < len(args) and args[at].startswith("-"):
        if args[at] == "-C" and at + 1 < len(args) and where is not None:  # each -C is taken from the one before, as git does
            path = os.path.expanduser(args[at + 1])
            where = os.path.join(where, path) if where or os.path.isabs(path) else ""
        if args[at].split("=", 1)[0] in ("--git-dir", "--work-tree"):
            where = None
        at += 2 if args[at] in ("-C", "-c", "--git-dir", "--work-tree") else 1
    if at >= len(args) or args[at] != "push":
        return ""
    if where and os.path.isabs(where):
        repos = _unguarded()
        if repos and lab.inside(where, repos):
            return ""
    options = [word for word in args[at + 1:] if word.startswith("-") and word != "--"]
    positional = [word for word in args[at + 1:] if not word.startswith("-")]
    if "--force" in options or any(re.fullmatch(r"-[a-zA-Z]*f[a-zA-Z]*", word) for word in options) or any(word.startswith("+") for word in positional):
        return "no force-push. After a rebase the chief of staff asked for, `git push --force-with-lease`"
    if any(word.rsplit(":", 1)[-1].replace("refs/heads/", "") in ("main", "master") for word in positional[1:]):
        return "never push the default branch. Push your own and open a PR"
    return ""


def _one(words, cwd="") -> str:
    words = _strip_leads(words)
    if not words:
        return ""
    program, args = os.path.basename(words[0]), words[1:]
    if program in SHELLS and "-c" in args[:-1]:
        return refused(args[args.index("-c") + 1], cwd)
    if program == "eval":
        return refused(" ".join(args), cwd)
    if program == "git":
        return _git(args, cwd)
    if program == "gh" and args[:2] == ["pr", "merge"] and "--admin" in args:
        return "never --admin: it goes round the reviews"
    if program == "rex" and "server" in args and "stop" in args and "-S" not in args:
        return "that stops every session on the server, the human's included"
    return ""


def refused(command, cwd="") -> str:
    """Why this command may not run from `cwd`, or an empty string. A line that moves (`cd`, `pushd`) has no cwd a push can be
    exempt by, only an absolute `git -C`; one that names GIT_DIR or GIT_WORK_TREE has no exempt push at all."""
    text = str(command or "")
    commands = _words(text)
    if cwd is not None and re.search(r"\bGIT_(DIR|WORK_TREE)\b", text):
        cwd = None
    elif cwd and any(os.path.basename((_strip_leads(words) or [""])[0]) in MOVES for words in commands):
        cwd = ""
    for words in commands:
        why = _one(words, cwd)
        if why:
            return why
    return ""


def answer(event) -> dict:
    """The hook's reply to a PreToolUse event, or nothing."""
    if event.get("tool_name") != "Bash":
        return {}
    why = refused((event.get("tool_input") or {}).get("command"), str(event.get("cwd") or ""))
    if not why:
        return {}
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": f"athena rule: {why}"}}


def commands():
    return {}
