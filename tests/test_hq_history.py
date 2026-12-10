"""HQ-HISTORY: every past HQ conversation is kept in the state dir as what was said, past Claude Code's transcript cleanup, and can
be listed, read, searched and resumed: `athena hq history|show|resume` and the dash's History page."""
import json
import os
import stat
from unittest import mock

from harness import Case, store
from test_dash_server import DashCase, get

from athena.caps import hq, hq_history
from athena.caps.hq_history import render, terminal
from athena.cli import UserError
from athena.kernel import agents, config


def _entry(uuid, parent, kind, content, ts, **extra):
    return {"uuid": uuid, "parentUuid": parent, "type": kind, "timestamp": ts, "message": {"role": kind, "content": content}, **extra}


def transcript(home, session, entries, name="athena", project="-proj"):
    """A Claude Code transcript under HOME's ~/.claude: its head names its agent, as `claude --name` writes it."""
    folder = home / ".claude" / "projects" / project
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{session}.jsonl"
    head = [{"type": "custom-title", "customTitle": name, "sessionId": session},
            {"type": "agent-name", "agentName": name, "sessionId": session}]
    path.write_text("".join(json.dumps(e) + "\n" for e in head + entries))
    return path


def conversation(said_last="ship it"):
    """A conversation as HQ's transcript holds one: the human, HQ's text split over two entries and a tool call between, a message the
    watch sent (queued while HQ was busy, then delivered), a subagent's turn, a message the human edited and sent again, and the
    noise Claude Code writes into a turn."""
    watch = '<cross-session-message from-name="athena-watch">\nathena watch 11:22: w1 pr opened #7\n</cross-session-message>'
    return [
        _entry("u1", None, "user", "How is the dedup going?", "2026-12-10T09:00:00Z"),
        _entry("a1", "u1", "assistant", [{"type": "thinking", "thinking": "hidden"}, {"type": "text", "text": "Checking the dedup."}],
               "2026-12-10T09:00:05Z"),
        _entry("a2", "a1", "assistant", [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}], "2026-12-10T09:00:06Z"),
        _entry("r1", "a2", "user", [{"type": "tool_result", "tool_use_id": "t1", "content": "secret tool output"}], "2026-12-10T09:00:07Z"),
        _entry("a3", "r1", "assistant", [{"type": "text", "text": "The dedup is merged."}], "2026-12-10T09:00:08Z"),
        {"uuid": "q1", "parentUuid": "a3", "type": "attachment", "timestamp": "2026-12-10T09:01:00Z",
         "attachment": {"type": "queued_command", "prompt": watch}},
        _entry("m1", "q1", "user", f"Another Claude session sent a message:\n{watch}\n\nThis came from another Claude session",
               "2026-12-10T09:01:30Z", isMeta=True),
        _entry("s1", "m1", "assistant", [{"type": "text", "text": "a subagent's own words"}], "2026-12-10T09:01:40Z", isSidechain=True),
        _entry("n1", "m1", "user", "<task-notification>\n<task-id>x</task-id>", "2026-12-10T09:02:00Z"),
        _entry("b1", "n1", "user", "<bash-input>gh pr view 7</bash-input>", "2026-12-10T09:02:30Z"),
        _entry("b2", "b1", "user", "<bash-stdout>#7 open</bash-stdout><bash-stderr></bash-stderr>", "2026-12-10T09:02:31Z"),
        _entry("e1", "b2", "user", "first try, abandoned", "2026-12-10T09:03:00Z"),
        _entry("e2", "e1", "assistant", [{"type": "text", "text": "an answer to the abandoned try"}], "2026-12-10T09:03:05Z"),
        _entry("e3", "b2", "user", said_last, "2026-12-10T09:04:00Z"),
        _entry("e4", "e3", "assistant", [{"type": "text", "text": "Shipping."}], "2026-12-10T09:04:05Z"),
    ]


class Turns(Case):

    def test_a_transcript_reads_as_what_the_human_and_hq_said_and_what_was_sent_to_hq(self):
        path = transcript(self.home, "s-old", conversation())
        said = hq_history.turns(path)
        self.assertEqual([(t["who"], t.get("from"), t["text"]) for t in said], [
            ("you", None, "How is the dedup going?"),
            ("hq", None, "Checking the dedup."),
            ("tool", None, "Bash(ls)"),
            ("hq", None, "The dedup is merged."),
            ("from", "athena-watch", "athena watch 11:22: w1 pr opened #7"),
            ("you", None, "! gh pr view 7"),
            ("you", None, "ship it"),
            ("hq", None, "Shipping."),
        ], "no thinking, tool result, subagent turn or task notice; a tool call one line; the queued message once; "
           "the abandoned branch gone")

    def test_images_the_human_pasted_are_kept_by_their_number(self):
        import base64
        png = b"\x89PNG\r\n\x1a\nfake"
        entries = [_entry("u1", None, "user", [{"type": "text", "text": "see [Image #3] and [Image #4]"},
                                                {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                                             "data": base64.b64encode(png).decode()}},
                                                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                                             "data": base64.b64encode(b"jpg").decode()}}],
                          "2026-12-10T09:00:00Z")]
        folder = self.tmp / "images"
        said = hq_history.turns(transcript(self.home, "s-img", entries), folder)
        self.assertEqual(said[0]["images"], {"3": "3.png", "4": "4.jpg"})
        self.assertEqual((folder / "3.png").read_bytes(), png)
        self.assertEqual(stat.S_IMODE(os.stat(folder / "3.png").st_mode), 0o600)

    def test_a_tool_call_reads_as_claude_code_heads_it(self):
        line = hq_history._tool_line
        self.assertEqual(line({"name": "Bash", "input": {"command": "gh pr view 7\n  --json x"}}), "Bash(gh pr view 7 --json x)")
        self.assertEqual(line({"name": "Read", "input": {"file_path": "/a/b/hq.py"}}), "Read(hq.py)")
        self.assertEqual(line({"name": "mcp__claude_ai_Slack__slack_read_thread", "input": {}}), "slack_read_thread")

    def test_a_transcript_whose_chain_breaks_keeps_everything(self):
        entries = conversation()
        entries[0]["parentUuid"] = "from-a-file-gone"
        said = [t["text"] for t in hq_history.turns(transcript(self.home, "s-old", entries))]
        self.assertIn("first try, abandoned", said, "an entry whose parent can't be found means the tree can't be trusted")

    def test_only_a_transcript_named_as_hq_is_hqs(self):
        self.assertTrue(hq_history.is_hq(transcript(self.home, "s-hq", conversation())))
        self.assertFalse(hq_history.is_hq(transcript(self.home, "s-w", conversation(), name="w1")))


class Archive(Case):

    def setUp(self):
        super().setUp()
        hq._save({"session": "s-live", "cwd": str(self.tmp)})

    def test_scan_copies_every_past_hq_conversation_but_the_running_one(self):
        transcript(self.home, "s-old", conversation())
        transcript(self.home, "s-live", conversation("still going"))
        transcript(self.home, "s-worker", conversation(), name="w1")
        self.assertEqual(hq_history.scan(), ["s-old"])
        self.assertEqual(set(hq_history.index()), {"s-old"})
        self.assertEqual(hq_history.scan(), [], "a copy whose transcript has not grown is left as it is")
        self.assertFalse(store.read_dict(hq_history.folder() / "scan.json")[str(self.home / ".claude/projects/-proj/s-worker.jsonl")])

    def test_a_copy_outlives_its_transcript(self):
        path = transcript(self.home, "s-old", conversation())
        hq_history.scan()
        path.unlink()  # Claude Code's cleanupPeriodDays
        meta = hq_history.find("1")
        self.assertEqual(meta["session"], "s-old")
        self.assertIn("ship it", [t["text"] for t in hq_history.read(meta)])

    def test_a_copy_is_made_again_once_its_transcript_grew_or_an_older_reading_made_it(self):
        path = transcript(self.home, "s-old", conversation())
        hq_history.scan()
        path.write_text(path.read_text() + json.dumps(_entry("e5", "e4", "user", "one more", "2026-12-10T10:00:00Z")) + "\n")
        self.assertEqual(hq_history.scan(), ["s-old"])
        self.assertIn("one more", [t["text"] for t in hq_history.read(hq_history.find("s-old"))])
        with mock.patch.object(hq_history, "FORMAT", hq_history.FORMAT + 1):
            self.assertEqual(hq_history.scan(), ["s-old"])

    def test_the_archive_is_the_owners_alone(self):
        transcript(self.home, "s-old", conversation())
        hq_history.scan()
        folder = hq_history.folder()
        self.assertEqual(stat.S_IMODE(os.stat(folder).st_mode), 0o700)
        for name in ("s-old.json", "index.json"):
            self.assertEqual(stat.S_IMODE(os.stat(folder / name).st_mode), 0o600, name)

    def test_a_lost_index_is_rebuilt_from_the_copies(self):
        transcript(self.home, "s-old", conversation())
        hq_history.scan()
        (hq_history.folder() / "index.json").unlink()
        self.assertEqual(set(hq_history.index()), {"s-old"})

    def test_numbers_count_back_from_the_running_hq(self):
        transcript(self.home, "s-older", [_entry("x1", None, "user", "older ask", "2026-12-09T09:00:00Z")])
        transcript(self.home, "s-old", conversation())
        transcript(self.home, "s-live", [_entry("l1", None, "user", "live ask", "2026-12-10T12:00:00Z")])
        rows = hq_history.conversations()
        self.assertEqual([(r["n"], r["session"], bool(r.get("live"))) for r in rows],
                         [(0, "s-live", True), (1, "s-old", False), (2, "s-older", False)])
        self.assertEqual(rows[0]["first"], "live ask")
        self.assertEqual(hq_history.find("s-olde")["session"], "s-older")
        with self.assertRaisesRegex(UserError, "names 2 conversations"):
            hq_history.find("s-ol")

    def test_search_finds_a_turn_in_any_conversation_and_leaves_messages_out_unless_asked(self):
        transcript(self.home, "s-old", conversation())
        found = hq_history.search("DEDUP")
        self.assertEqual([(m["session"], t["who"]) for m, _, t in found], [("s-old", "you"), ("s-old", "hq"), ("s-old", "hq")])
        self.assertEqual(hq_history.search("pr opened"), [])
        self.assertEqual(len(hq_history.search("pr opened", messages=True)), 1)


class Rotation(Case):

    def test_a_rotation_keeps_the_conversation_it_ended_with_the_handoff_it_left(self):
        transcript(self.home, "s-old", conversation())
        hq._save({"session": "s-old", "cwd": str(self.tmp)})
        with mock.patch.object(hq, "_cycle", return_value={"space": "s"}):
            hq.rotate("- waiting on w1's review")
        meta = hq_history.index()["s-old"]
        self.assertEqual(meta["ended_by"], "rotation")
        self.assertIn("waiting on w1's review", hq_history.handoff_text(meta))
        self.assertIn("athena hq show 1 --grep", store.path("handoff.md").read_text())

    def test_a_rotation_that_cannot_keep_it_still_rotates(self):
        hq._save({"session": "s-gone", "cwd": str(self.tmp)})
        with mock.patch.object(hq, "_cycle", return_value={"space": "s"}):
            self.assertEqual(hq.rotate("threads")["outcome"], "rotated")


class Commands(Case):

    def setUp(self):
        super().setUp()
        hq._save({"session": "s-live", "cwd": str(self.tmp)})
        transcript(self.home, "s-old", conversation())

    def test_history_lists_and_show_reads_one(self):
        out = self.cli("hq", "history")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("How is the dedup going?", out.stdout)
        shown = self.cli("hq", "show", "1")
        self.assertIn("## You · ", shown.stdout)
        self.assertIn("Shipping.", shown.stdout)
        self.assertNotIn("pr opened", shown.stdout, "messages to HQ only with --messages")
        self.assertIn("pr opened", self.cli("hq", "show", "1", "--messages").stdout)

    def test_grep_searches_every_conversation_and_show_narrows_to_its_turns(self):
        out = self.cli("hq", "history", "--grep", "dedup")
        self.assertIn("3 turns hold 'dedup'", out.stdout)
        shown = self.cli("hq", "show", "1", "--grep", "dedup").stdout
        self.assertIn("The dedup is merged.", shown)
        self.assertNotIn("Shipping.", shown)

    def test_show_names_what_it_cannot_find(self):
        out = self.cli("hq", "show", "9")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("no HQ conversation '9'", out.stderr)

    def test_resume_forks_it_into_a_window_named_apart_that_scan_never_takes_for_hq(self):
        meta = hq_history.find("1")
        out = hq_history.resume(meta)
        launches = list(store.path("run").glob("hq-past-*.sh"))
        self.assertEqual(len(launches), 1, launches)
        text = launches[0].read_text()
        for word in ("--resume s-old", "--fork-session", f"--session-id {out['fork']}", "--name hq-past-"):
            self.assertIn(word, text)
        self.assertNotIn(f"--name {config.hq_name()} ", text)
        transcript(self.home, out["fork"], conversation())  # a fork carries the old head, HQ's agent name in it
        self.assertNotIn(out["fork"], hq_history.scan())

    def test_resume_refuses_the_running_hq_and_a_conversation_whose_transcript_is_gone(self):
        transcript(self.home, "s-live", conversation())
        with self.assertRaisesRegex(UserError, "running HQ"):
            hq_history.resume(hq_history.find("0"))
        hq_history.scan()
        (self.home / ".claude/projects/-proj/s-old.jsonl").unlink()
        with self.assertRaisesRegex(UserError, "athena hq show 1"):
            hq_history.resume(hq_history.find("1"))


class Render(Case):
    """render.py: Markdown for a terminal, as Claude Code draws it."""

    def test_a_link_is_its_text_and_clickable(self):
        line = render.markdown("see [#13624](https://github.com/o/r/pull/13624) and https://x.io/a.", 80)[0]
        self.assertEqual(render.plain(line), "see #13624 and https://x.io/a.")
        out = render.ansi(line)
        self.assertIn("\x1b]8;;https://github.com/o/r/pull/13624\x1b\\", out)
        self.assertIn("\x1b]8;;https://x.io/a\x1b\\", out, "a sentence's full stop is not the link's")

    def test_bold_code_headings_and_lists_lose_their_marks(self):
        lines = render.markdown("## Title\n**bold** and `code`\n- item one\n1. first\n> quoted\n```\nraw **x**\n```", 80)
        self.assertEqual([render.plain(line) for line in lines],
                         ["Title", "bold and code", "• item one", "1. first", "│ quoted", "  raw **x**"])
        self.assertIn(("bold", "under"), [s for _, s, _ in lines[0]])
        self.assertIn(("code",), [s for _, s, _ in lines[1]])

    def test_a_wrapped_item_continues_under_its_text_within_the_width(self):
        lines = render.markdown("- " + "word " * 30, 40)
        self.assertTrue(all(render.width_of(render.plain(line)) <= 40 for line in lines))
        self.assertTrue(render.plain(lines[1]).startswith("  word"))

    def test_a_table_lines_up(self):
        lines = render.markdown("| a | bb |\n|---|---|\n| ccc | d |", 80)
        self.assertEqual([render.plain(line) for line in lines], ["a   │ bb", "ccc │ d "])

    def test_an_image_links_to_what_was_pasted(self):
        line = render.inline("look [Image #2] and [Image #9]", (), {"2": "http://127.0.0.1/hq/s/image/2"})
        out = render.ansi(line)
        self.assertIn("\x1b]8;;http://127.0.0.1/hq/s/image/2\x1b\\", out)
        self.assertEqual(out.count("\x1b]8;;http"), 1, "an image the transcript didn't hold is no link")

    def test_wide_characters_count_twice(self):
        self.assertEqual(render.width_of("ab😀"), 4)
        self.assertEqual(render.width_of(render.plain(render.wrap([("😀" * 30, (), None)], 10)[0])), 10)


class Browse(Case):
    """`athena hq browse`: its state and layout apart from curses, and its window beside HQ."""

    def setUp(self):
        super().setUp()
        hq._save({"session": "s-live", "cwd": str(self.tmp)})
        transcript(self.home, "s-older", [_entry("x1", None, "user", "an older ask", "2026-12-09T09:00:00Z")])
        transcript(self.home, "s-old", conversation())

    def text(self, b, width=80):
        return "\n".join(render.plain(line) for line in b.lines(width))

    def test_a_conversation_reads_as_claude_code_shows_one(self):
        b = hq_history.Browser()
        text = self.text(b)
        self.assertIn("> How is the dedup going?", text)
        self.assertIn("● Checking the dedup.", text)
        self.assertIn("⎿ Ran 1 tool call: Bash(ls)", text)
        self.assertIn("› Message from @athena-watch: athena watch 11:22: w1 pr opened #7", text)

    def test_a_search_keeps_the_conversations_that_hold_it_and_opens_each_at_its_first_hit(self):
        b = hq_history.Browser()
        self.assertEqual([r["session"] for r in b.shown], ["s-old", "s-older"])
        b.filter("older ask")
        self.assertEqual([r["session"] for r in b.shown], ["s-older"])
        b.filter("Shipping")
        b.first_hit(60)
        self.assertIn("Shipping.", render.plain(b.lines(60)[b.scroll + 2]))
        b.filter("")
        self.assertEqual(len(b.shown), 2)

    def test_up_and_down_pick_a_conversation_in_the_list_and_scroll_when_reading(self):
        b = hq_history.Browser()
        terminal.handle(b, "down", 60, 10)
        self.assertEqual(b.current()["session"], "s-older")
        terminal.handle(b, "down", 60, 10)
        self.assertEqual(b.pick, 1, "never past the last")
        terminal.handle(b, "[", 60, 10)
        self.assertEqual(b.pick, 0)
        terminal.handle(b, "right", 60, 10)
        terminal.handle(b, "pgdn", 60, 10)
        self.assertEqual((b.pick, b.focus, b.scroll), (0, "read", 10))

    def test_tools_and_messages_unfold_and_hide(self):
        b = hq_history.Browser()
        terminal.handle(b, "m", 80, 10)
        self.assertIn("⎿ Bash(ls)", self.text(b))
        terminal.handle(b, "h", 80, 10)
        self.assertNotIn("Bash(ls)", self.text(b))
        self.assertNotIn("pr opened", self.text(b))

    def test_window_opens_beside_hq_once_and_brings_it_forward_after(self):
        from athena.kernel import caps
        backend = caps.CTX.backend
        place = backend.create("athena", str(self.tmp), ["/bin/sh", "x"], block_label="athena", window_label="athena")
        hq._save({**hq.load(), "space": place.space, "window": place.window, "block": place.block})
        with mock.patch.object(type(backend), "focus") as focus:
            first = hq_history.open_window()
            self.assertEqual((first["outcome"], first["space"]), ("opened", place.space))
            self.browser_runs()
            again = hq_history.open_window()
        self.assertEqual((again["outcome"], again["block"]), ("focused", first["block"]))
        focus.assert_called_once()

    def browser_runs(self):
        """As the browser in the window does when it starts."""
        store.write_text(store.path("run", "hq-browse.pid"), f"{os.getpid()}\n")

    def test_a_window_whose_browser_exited_is_replaced(self):
        from athena.backends import fake
        from athena.kernel import caps
        backend = caps.CTX.backend
        place = backend.create("athena", str(self.tmp), ["/bin/sh", "x"], block_label="athena", window_label="athena")
        hq._save({**hq.load(), "space": place.space, "window": place.window, "block": place.block})
        first = hq_history.open_window(focus=False)
        self.assertIn(f"{terminal.WINDOW_ENV}=1", " ".join(fake._load()["spaces"][place.space]["blocks"][first["block"]]["argv"]))
        again = hq_history.open_window(focus=False)  # no browser recorded its pid: the block it left is dead
        self.assertEqual(again["outcome"], "opened")
        self.assertNotIn(first["block"], fake._load()["spaces"][place.space]["blocks"])

    def test_a_rotation_keeps_the_window_right_after_hqs_and_never_brings_it_forward(self):
        from athena.backends import fake
        from athena.kernel import caps
        backend = caps.CTX.backend
        place = backend.create("athena", str(self.tmp), ["/bin/sh", "x"], block_label="athena", window_label="athena")
        other = backend.new_window(place.space, str(self.tmp), ["sh"], window_label="notes")
        hq._save({**hq.load(), "space": place.space, "window": place.window, "block": place.block})
        with mock.patch.object(hq, "_cycle", return_value=hq.load()), mock.patch.object(type(backend), "focus") as focus:
            hq.rotate("threads")
            self.browser_runs()
            hq.rotate("threads")
        windows = list(fake._load()["spaces"][place.space]["windows"])
        kept = store.read_dict(store.path("run", "hq-browse.json"))
        self.assertEqual(windows, [place.window, kept["window"], other.window], "one, right after HQ's, however many rotations")
        focus.assert_not_called()

    def test_the_window_can_be_turned_off(self):
        self.write_config(hq_history_window=False)
        self.assertEqual(hq_history.ensure_window(), "off (hq_history_window)")

    def test_browse_without_a_terminal_says_what_to_run_instead(self):
        out = self.cli("hq", "browse")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("--window", out.stderr)


class Page(DashCase):

    def setUp(self):
        super().setUp()
        self.d = self.copy_fixture()
        store.write_json(self.d / "hq.json", {"session": "s-live"})
        transcript(self.home, "s-old", conversation())
        self.old = "0f9b2a54-1c2d-4e5f-8a9b-0c1d2e3f4a5b"
        transcript(self.home, self.old, conversation("ship the <b>dedup</b>"))
        self.srv, self.base = self.start(self.d)

    def test_the_history_page_lists_every_conversation_and_the_nav_links_it(self):
        r, body = get(self.base, "/hq")
        self.assertEqual(r.status, 200)
        self.assertIn(f'href="/hq/{self.old}"', body)
        self.assertIn("How is the dedup going?", body)
        _, main = get(self.base, "/")
        self.assertIn('href="/hq"', main)

    def test_a_search_links_each_turn_in_its_conversation(self):
        _, body = get(self.base, "/hq?q=dedup")
        self.assertIn(f'href="/hq/{self.old}?q=dedup#t', body)
        self.assertIn("turns</span>", body)

    def test_a_conversation_reads_in_full_escaped_with_its_hits_marked(self):
        r, body = get(self.base, f"/hq/{self.old}?q=dedup")
        self.assertEqual(r.status, 200)
        self.assertIn('class="turn you hit"', body)
        self.assertIn("Shipping.", body)
        self.assertNotIn("<b>dedup</b>", body, "what was said is text, never markup")
        self.assertNotIn("pr opened", body)
        self.assertIn("pr opened", get(self.base, f"/hq/{self.old}?messages=1")[1])

    def test_an_unknown_or_malformed_conversation_is_a_404(self):
        self.assertEqual(get(self.base, "/hq/0f9b2a54-1c2d-4e5f-8a9b-ffffffffffff")[0].status, 404)
        self.assertEqual(get(self.base, "/hq/..%2fhq.json")[0].status, 404)
        self.assertEqual(get(self.base, "/hq/s-old")[0].status, 404)
        self.assertEqual(get(self.base, f"/hq/{self.old}/image/..%2f..%2fhq.json")[0].status, 404)
        self.assertEqual(get(self.base, f"/hq/{self.old}/image/1")[0].status, 404, "no image kept by that number")

    def test_a_pasted_image_is_served_and_linked_from_its_turn(self):
        import base64
        session = "1a2b3c4d-1c2d-4e5f-8a9b-0c1d2e3f4a5b"
        transcript(self.home, session, [_entry("u1", None, "user", [
            {"type": "text", "text": "look at [Image #1]"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(b"png!").decode()}}],
            "2026-12-10T09:00:00Z")])
        _, body = get(self.base, f"/hq/{session}")
        self.assertIn(f'href="/hq/{session}/image/1"', body)
        r, data = get(self.base, f"/hq/{session}/image/1")
        self.assertEqual((r.status, r.header("Content-Type"), data), (200, "image/png", "png!"))
