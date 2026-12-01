"""WORKER-NAMES: a worker is named for what its ticket is (`context-engine`), not its Linear id, and nothing reads a ticket
from the name: the ledger's `linear` field is the ticket."""
from harness import Case, ROOT

from athena.caps import spawn
from athena.caps.dash.state import Ask, Snapshot, Worker
from athena.caps.dash.view import build

NOW = 1791500000


class Label(Case):
    def test_a_one_word_name_taken_from_the_title_keeps_its_word(self):
        self.assertEqual(spawn.label_for("toolbar", "Toolbar icons", "PLT-1"), "Toolbar icons")

    def test_a_blurb_name_keeps_the_title_and_the_linear_id_is_dropped(self):
        self.assertEqual(spawn.label_for("gemini-check", "PLT-2: Gemini check", "PLT-2"), "Gemini check")
        self.assertEqual(spawn.label_for("gemini-check", "gemini-check: verify keys", "PLT-2"), "gemini-check: verify keys")

    def test_an_id_named_worker_still_loses_its_id_through_linear(self):
        self.assertEqual(spawn.label_for("plt-3", "PLT-3: Search filters", "PLT-3"), "Search filters")

    def test_no_title_falls_back_to_the_branch_then_the_name(self):
        self.assertEqual(spawn.label_for("context-engine", None, None, "you/context-engine"), "context engine")
        self.assertEqual(spawn.label_for("context-engine"), "context-engine")


class DashTicket(Case):
    def _row(self, worker):
        s = Snapshot(workers=[worker])
        s.asks = [Ask(id="a1", kind="request", next="athena", name="Context engine follow-up", text="look at the cache",
                      workers=[worker.name], created=NOW - 60)]
        v = build(s, NOW)
        rows = [it for it in v.needs_you + v.in_progress + v.ready + v.done if it.id == "w-" + worker.name]
        self.assertEqual(len(rows), 1, f"no row for {worker.name}")
        return rows[0]

    def test_a_worker_with_no_linear_shows_no_ticket_when_an_item_folds_into_its_row(self):
        row = self._row(Worker(name="context-engine", state="live", title="Context engine caches", updated=NOW))
        self.assertEqual(row.ticket, "", "the name is not a ticket")
        self.assertEqual(row.title, "Context engine caches")
        self.assertIn("context-engine", row.search(), "the row is still found by its worker's name")

    def test_a_worker_with_linear_shows_its_ticket_from_the_ledger(self):
        row = self._row(Worker(name="context-engine", state="live", linear="PLT-7395", title="Context engine caches",
                               updated=NOW))
        self.assertEqual(row.ticket, "PLT-7395")


class Docs(Case):
    def test_the_naming_rule_says_a_blurb_not_the_ticket_id(self):
        skill = (ROOT / "plugin" / "skills" / "athena" / "SKILL.md").read_text()
        hq = (ROOT / "prompts" / "hq.md").read_text()
        for text in (skill, hq):
            self.assertNotIn("lowercase ticket id", text)
            self.assertIn("context-engine", text)
        self.assertNotIn("▶ abc-112", skill)
        self.assertNotIn("▲ abc-112", skill)
