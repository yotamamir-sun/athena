"""What each role may do without asking: a permission profile per role, generated and diffed by `install`, and put in each session's
`--settings`. Standing grants are rules here, not memories.
"""
import difflib
import json

from athena.cli import UserError
from athena.kernel import caps, config, store

SUMMARY = "what each role may do without asking"
READS = ["Bash(git status:*)", "Bash(git diff:*)", "Bash(git log:*)", "Bash(git show:*)", "Bash(git branch:*)", "Bash(git fetch:*)",
         "Bash(gh pr view:*)", "Bash(gh pr diff:*)", "Bash(gh pr checks:*)", "Bash(gh pr list:*)", "Bash(gh run view:*)"]
ROLES = {
    "worker": {"allow": READS + ["Bash(git add:*)", "Bash(git commit:*)", "Bash(git push:*)", "Bash(git rebase:*)", "Bash(gh pr create:*)",
                                 "Bash(athena heavy:*)", "Bash(athena whoami:*)", "Bash(athena report:*)", "Bash(aws sso login:*)", "Bash(docker run --rm:*)"],
               "deny": []},
    "hq": {"allow": READS + ["Bash(athena:*)", "Bash(gh pr merge --match-head-commit:*)"],
           "deny": []},  # no deny lists: the human's own settings and auto mode decide, as in the old athena
}


def _file(role):
    return store.path("profiles", f"{role}.json")


def built(role) -> dict:
    """What ships, with the human's grants from config. A grant adds to allow; nothing here can take a deny away."""
    if role not in ROLES:
        raise UserError(f"no role {role}: {', '.join(ROLES)}")
    grants = (config.rex("grants") or {}).get(role) or []
    extra = list(config.get("hq_allow") or []) if role == "hq" else []
    allow = list(dict.fromkeys(ROLES[role]["allow"] + list(grants) + extra))
    return {"allow": allow, "deny": list(ROLES[role]["deny"])}


def permissions(role) -> dict:
    """As generated, else as built. A deny written by an earlier build is dropped: there are none now."""
    written = store.read_dict(_file(role))
    fresh = built(role)
    if not written:
        return fresh
    return {"allow": list(dict.fromkeys((written.get("allow") or []) + fresh["allow"])), "deny": fresh["deny"]}


def _text(profile) -> list:
    return json.dumps(profile, indent=1, sort_keys=True).splitlines()


def diff(role) -> list:
    before = store.read_dict(_file(role))
    if not before:
        return []
    return [line for line in difflib.unified_diff(_text(before), _text(built(role)), f"{role} now", f"{role} after", lineterm="")]


def write_all() -> dict:
    """{role: what changed}. A first write has no lines to show, and says so with None."""
    out = {}
    for role in ROLES:
        first = not _file(role).exists()
        out[role] = None if first else diff(role)
        store.write_text(_file(role), json.dumps(built(role), indent=1, sort_keys=True) + "\n")
    return out


def grant(role, rule):
    def add(rex):
        grants = dict(rex["grants"]) if isinstance(rex.get("grants"), dict) else {}
        rules = [r for r in grants.get(role) or [] if isinstance(r, str)]
        grants[role] = rules + ([rule] if rule not in rules else [])
        rex["grants"] = grants
    try:
        config.update_rex(add)
    except ValueError as exc:
        raise UserError(str(exc))
    store.write_text(_file(role), json.dumps(built(role), indent=1, sort_keys=True) + "\n")
    return grant_live(role, rule)


def _settings_of(role) -> list:
    """The settings files sessions of `role` were started with: HQ's hq-rex.json, or each worker's settings/<w>.json."""
    folder = store.path("settings")
    if not folder.is_dir():
        return []
    if role == "hq":
        return [p for p in [folder / "hq-rex.json"] if p.is_file()]
    found = []
    for path in sorted(folder.glob("*.json")):
        if path.name == "hq-rex.json":
            continue
        env = store.read_dict(path).get("env")
        if isinstance(env, dict) and env.get("ATHENA_WORKER"):
            found.append(path)
    return found


def grant_live(role, rule) -> list:
    """The rule added to every existing settings file of the role, so a session relaunched on its settings (`athena relaunch`) has it
    too: a grant used to reach only sessions started after it. Returns the files it changed; one already holding the rule is left."""
    changed = []
    for path in _settings_of(role):
        settings = store.read_dict(path)
        if not settings:
            continue
        perms = settings.get("permissions") if isinstance(settings.get("permissions"), dict) else {}
        allow = [r for r in perms.get("allow") or [] if isinstance(r, str)]
        if rule in allow:
            continue
        settings["permissions"] = {**perms, "allow": allow + [rule]}
        store.write_text(path, json.dumps(settings, indent=2) + "\n")
        changed.append(path)
    return changed


def _configure(p):
    p.add_argument("action", nargs="?", choices=["show", "diff", "grant"], default="show")
    p.add_argument("role", nargs="?", choices=list(ROLES))
    p.add_argument("rule", nargs="?", help="grant: a Claude permission rule, such as 'Bash(aws sso login:*)'")


def _run(args):
    if args.action == "grant":
        if not (args.role and args.rule):
            raise UserError("athena profiles grant <role> '<rule>'")
        changed = grant(args.role, args.rule)
        live = f" {len(changed)} existing {args.role} settings file(s) have it too: `athena relaunch` picks it up." if changed else ""
        print(f"{args.role} may now: {args.rule}. A session started from now on has it.{live}")
        return 0
    for role in ([args.role] if args.role else ROLES):
        if args.action == "diff":
            print("\n".join(diff(role)) or f"{role}: no change")
        else:
            print(json.dumps({role: permissions(role)}, indent=1))
    return 0


def commands():
    return {"profiles": caps.Command(SUMMARY, _configure, _run)}
