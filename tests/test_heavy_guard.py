"""HEAVY-GUARD: a worker can't run a compile, generate or test command outside `athena heavy`, nor a whole-suite run at all."""
import json
import os
import subprocess

from harness import BIN, Case, store

from athena.caps import heavy, hooks, hq, spawn

REFUSED = [
    "pnpm --dir X exec vitest run a/b.test.ts",  # unwrapped, even scoped
    "NODE_OPTIONS=--x pnpm exec vitest run",  # no paths
    "athena heavy -- env NODE_OPTIONS=--x pnpm exec vitest run",  # no paths, even wrapped
    "NODE_OPTIONS=--x athena heavy -- pnpm exec vitest run",
    "athena heavy --wait 60 -- pnpm --dir X exec vitest",
    "go test ./...",
    "athena heavy -- go test ./...",
    "athena heavy -- go test ./internal/...",  # any /... pattern
    "go tool gqlgen generate",
    "go run github.com/99designs/gqlgen generate",
    "pnpm build",
    "pnpm run build",
    "npm run typecheck",
    "yarn build",
    "pnpm test",
    "athena heavy -- pnpm test",  # the package's whole suite
    "athena heavy -- pnpm --filter dashboard test",
    "athena heavy -- pnpm test --filter dashboard",
    "athena heavy -- pnpm -r build",  # every package
    "athena heavy -- pnpm -r exec tsc --noEmit",
    "cd x && pnpm build",
    "cd x; go build ./cmd/a",
    "git status; tsc --noEmit -p tsconfig.json",
    "git fetch && athena heavy -- go test ./internal/foo && go vet ./internal/foo",  # the second isn't wrapped
    "ls | xargs go test",
    "timeout 600 npx vitest run a.test.ts",
    "node_modules/.bin/vitest run a.test.ts",
    "jest",
    "pnpm vitest run a.test.ts",
    "turbo run build",
    "pnpm next build",
    "go install ./cmd/a",
    "bash -c 'cd app && pnpm exec vitest run'",
    "(cd app && go test ./a)",
    "echo $(go build ./a)",
]
ALLOWED = [
    "athena heavy -- pnpm --dir X exec vitest run features/a",
    "athena heavy -- go test ./internal/foo",
    "git status",
    "grep -r vitest .",
    "gh pr checks 1",
    "cat package.json",
    "cat tsconfig.json",
    "gh run view 123 --log",
    "git commit -m 'go test ./... and pnpm build are refused'",
    "echo 'pnpm exec vitest run'",
    "rg 'go tool gqlgen' docs",
    "cd x && athena heavy -- pnpm --dir app exec vitest run a.test.ts",
    "NODE_OPTIONS=--max-old-space-size=4096 athena heavy -- pnpm exec vitest run features/a b/c.test.ts",
    "athena heavy -- pnpm --filter dashboard exec vitest run --reporter verbose features/a",
    "athena heavy -- go test -run TestX -count 1 ./internal/foo",
    "athena heavy -- go build -o bin/x ./cmd/x",
    "athena heavy -- go tool gqlgen generate",
    "athena heavy -- pnpm build",
    "athena heavy -- pnpm -r --filter dashboard build",
    "athena heavy -- pnpm test -- features/a.test.ts",
    "athena heavy -- bash -c 'cd app && pnpm exec tsc --noEmit'",
    "pnpm install",
    "go mod tidy",
    "go version",
    "vitest --version",
    "pnpm --dir app lint",
    "athena report --status DONE --verify 'scripts/test.sh -> pass'",
    "cat > notes.md <<'EOF'\ngo test ./...\npnpm build\nEOF",
    "git -C /x push mine yotam/heavy-guard",
]


class Refusals(Case):
    def test_heavy_commands_outside_athena_heavy_and_whole_suites_are_refused(self):
        for command in REFUSED:
            self.assertTrue(heavy.refused(command), command)

    def test_wrapped_scoped_runs_and_everyday_commands_pass(self):
        for command in ALLOWED:
            self.assertEqual(heavy.refused(command), "", command)

    def test_the_refusal_names_the_athena_heavy_form_and_says_to_scope_to_touched_files(self):
        unwrapped = heavy.refused("pnpm --dir X exec vitest run a/b.test.ts")
        self.assertIn("`athena heavy -- pnpm --dir X exec vitest run a/b.test.ts`", unwrapped)
        self.assertIn("scoped to the files or packages you touched", unwrapped)
        with_env = heavy.refused("cd app && NODE_OPTIONS=--x pnpm build")
        self.assertIn("`athena heavy -- env NODE_OPTIONS=--x pnpm build`", with_env, "a shell assignment needs env under athena heavy")
        whole = heavy.refused("athena heavy -- go test ./...")
        self.assertIn("whole-suite", whole)
        self.assertIn("`athena heavy -- <cmd>`", whole)
        self.assertIn("files or packages you touched", whole)
        self.assertIn("`athena heavy -- go test ./internal/foo`", whole)

    def test_the_hook_denies_in_claudes_words_and_only_bash(self):
        event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "pnpm build"}}
        said = json.loads(hooks.main_hook(json.dumps(event), {"ATHENA_WORKER": "w"}, guard="heavy"))["hookSpecificOutput"]
        self.assertEqual((said["hookEventName"], said["permissionDecision"]), ("PreToolUse", "deny"))
        self.assertTrue(said["permissionDecisionReason"].startswith("athena heavy guard: "))
        self.assertIn("athena heavy -- pnpm build", said["permissionDecisionReason"])
        allowed = {**event, "tool_input": {"command": "athena heavy -- pnpm build"}}
        self.assertEqual(hooks.main_hook(json.dumps(allowed), {"ATHENA_WORKER": "w"}, guard="heavy"), "")
        read = {**event, "tool_name": "Read", "tool_input": {"file_path": "pnpm build"}}
        self.assertEqual(hooks.main_hook(json.dumps(read), {"ATHENA_WORKER": "w"}, guard="heavy"), "")
        self.assertEqual(hooks.main_hook(json.dumps(event), {"ATHENA_WORKER": "w"}), "", "the rules' own hook leaves builds to the guard")

    def test_the_guard_runs_as_a_hook_from_the_command_line(self):
        event = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "go test ./..."}})
        done = subprocess.run([str(BIN), "hook", "heavy"], input=event, capture_output=True, text=True, env=os.environ, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")

class Settings(Case):
    def test_a_freshly_written_worker_settings_file_has_the_guard_and_hqs_has_none(self):
        settings = json.loads(spawn.settings_for("w", self.tmp / "b.md").read_text())
        guard = [e for e in settings["hooks"]["PreToolUse"] if e["hooks"][0]["command"].endswith(" hook heavy")]
        self.assertEqual(guard, [heavy.settings_entry()])
        self.assertEqual(guard[0]["matcher"], "Bash")
        self.assertEqual(guard[0]["hooks"][0]["command"], f'"{store.ROOT}/bin/athena" hook heavy')
        self.assertEqual(len(settings["hooks"]["PreToolUse"]), 2, "beside the rules' own hook")
        hq_settings = json.loads(hq._settings().read_text())
        self.assertFalse([e for e in hq_settings["hooks"]["PreToolUse"] if heavy._is_guard(e)], "HQ is never guarded")

    def test_an_older_workers_settings_get_the_guard_once(self):
        path = spawn.settings_for("old", self.tmp / "b.md")
        settings = json.loads(path.read_text())
        settings["hooks"]["PreToolUse"] = [e for e in settings["hooks"]["PreToolUse"] if not heavy._is_guard(e)]
        path.write_text(json.dumps(settings))
        self.assertTrue(heavy.guard_settings("old"))
        self.assertFalse(heavy.guard_settings("old"), "already there: left alone")
        after = json.loads(path.read_text())
        self.assertEqual([e for e in after["hooks"]["PreToolUse"] if heavy._is_guard(e)], [heavy.settings_entry()])
        self.assertEqual(after["env"], settings["env"], "nothing else changes")
        self.assertFalse(heavy.guard_settings("pi-w"), "no settings file, as a Pi worker has none: nothing written")
        self.assertFalse(store.path("settings", "pi-w.json").exists())
