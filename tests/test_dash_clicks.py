"""The dash's clicks reach it (incident a164: Snooze, Discuss and Auto-merge clicks lost all day). A browser opens at most six
connections to one host, and every dash tab held one for good with its own live stream: with six tabs open, every answer's POST and
every page load waited in the browser behind them and never reached the dash, while the page said it was sent. One tab now keeps the
only stream for all of them; a POST the dash does not answer says so; a restarted dash's token is fetched and the answer sent once
more; and a page that leaves after its answer was saved never turns that answer into a 503 or a "Broken pipe" that reads as lost."""
import contextlib
import io
import json
import re
import shutil
import threading
import urllib.error
import urllib.request

from harness import ROOT, Case

from athena.caps import items, watch
from athena.caps.dash import server, state

NOW = 1791500000
FIXTURE = ROOT / "tests" / "fixtures" / "dash" / "tickets"
APP_JS = (ROOT / "athena/caps/dash/static/app.js").read_text()


class Clicks(Case):
    def setUp(self):
        super().setUp()
        shutil.copytree(FIXTURE, self.state, dirs_exist_ok=True)
        self.dash = server.Server(self.state, 0, "acme", athena=False)
        self.dash.now = lambda: NOW
        httpd = server.DashHTTPServer(("127.0.0.1", 0), server.make_handler(self.dash))
        httpd.daemon_threads = True
        self.dash.port = httpd.server_address[1]
        self.dash.refresh(True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        self.base = f"http://127.0.0.1:{self.dash.port}"

    def post(self, body, path="/api/action", token=None):
        req = urllib.request.Request(self.base + path, method="POST", data=json.dumps(body).encode(), headers={
            "Content-Type": "application/json", "X-Athena-Token": token or self.dash.token, "Origin": self.base})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def test_a_tickets_cards_discuss_is_queued_and_rings_hq(self):
        _, html = self.dash.ticket_index()
        target = re.search(r'<li id="t-abc-202".*?<div class="acts ticket-acts" data-item="([^"]+)"', html, re.S)[1]
        self.assertEqual(self.post({"item": target, "discuss": True})[0], 202)
        self.assertEqual(self.post({"item": target, "text": "hold it until Friday"})[0], 202)
        entries = items.queue(now=NOW + 60)
        self.assertEqual([(e["item"], e.get("discuss"), e.get("reply")) for e in entries],
                         [(target, True, None), (target, None, "hold it until Friday")])
        lines = [line.text for line in items.tick(None, NOW + 60) if line.kind == "wake"]
        self.assertEqual(lines, [f"dash-queue {entries[-1]['seq']}"], "HQ is rung for it")
        self.assertTrue(watch.RING.match(lines[0]))

    def test_a_stale_token_is_refused_by_name_and_the_page_has_the_new_one(self):
        """A dash restarted since the page loaded refuses its token with "reload the page"; the page reads the new one from "/"."""
        code, out = self.post({"item": "t3", "discuss": True}, token="0" * 32)
        self.assertEqual((code, out.get("error")), (403, "reload the page"))
        with urllib.request.urlopen(self.base + "/", timeout=5) as r:
            fresh = re.search(r'<meta name="athena-token" content="([0-9a-f]+)">', r.read().decode())[1]
        self.assertEqual(fresh, self.dash.token)
        self.assertEqual(self.post({"item": "t3", "discuss": True}, token=fresh)[0], 202)

    def test_a_page_that_left_after_its_snooze_was_saved(self):
        """service-dash.log's `/api/item: [Errno 32] Broken pipe`: the snooze was saved, then writing the answer to a page already
        gone failed, and do_POST sent a 503 down the same dead socket. The snooze stands; the log says it was saved; no 503."""
        sent, real = [], server.Handler._json

        def gone(handler, code, obj):
            sent.append(code)
            if code == 200:
                raise BrokenPipeError(32, "Broken pipe")
            return real(handler, code, obj)

        log = io.StringIO()
        with mock_json(gone), contextlib.redirect_stderr(log):
            with self.assertRaises(Exception):  # the connection closes with no answer
                self.post({"item": "t2", "do": "snooze", "until": NOW + 3600}, path="/api/item")
        self.assertEqual(sent, [200], "never a 503 after the answer was saved")
        asks = {a.id: a for a in state.Store(self.state).load().asks}
        self.assertEqual(asks["t2"].snooze_until, NOW + 3600, "the snooze is saved")
        self.assertIn("/api/item: saved; the page left before the answer (BrokenPipeError)", log.getvalue())
        self.assertNotIn("could not be written", log.getvalue())

    def test_snooze_and_done_say_so_only_once_the_dash_has_them(self):
        """a164 was a Snooze: the page said "Snoozed" at the click, before the POST, and that faded in 5 s while a failure could
        come 15 s later. Now it says Sending… until the dash answers, then Snoozed (or Done); a failure says why, or that it may
        have been saved after all."""
        item = APP_JS[APP_JS.index("function itemCall("):APP_JS.index('undo.addEventListener("click"')]
        sending, posted = item.index('say("Sending…", false)'), item.index("postItem(body)")
        done = item.index('say(said, what === "done" || what === "snooze")')
        self.assertLess(sending, posted)
        self.assertLess(posted, done, "Snoozed and Done only in the .then, once the dash has it")
        self.assertLess(item.index(".then("), done)
        self.assertIn('if (err.unsure) say("Not done? " + err.message, false, 15000);', item)
        self.assertIn('else say("Not done: " + err.message, false, 15000);', item)

    def test_one_live_stream_for_every_tab(self):
        """The browser's six connections to the dash: each tab's own EventSource held one, so six tabs starved every POST and page
        load. One tab (the Web Lock's holder) keeps the only stream and passes its events to the others over a BroadcastChannel."""
        self.assertEqual(APP_JS.count('new EventSource("/events")'), 1)
        stream = APP_JS[APP_JS.index("function openStream(share)"):]
        self.assertIn('new EventSource("/events")', stream[:stream.index("\n}\n")], "opened only inside openStream")
        self.assertIn("navigator.locks.request(STREAM, () => new Promise(() => openStream(share)))", APP_JS, "held while the tab lives")
        self.assertIn("const share = new BroadcastChannel(STREAM);", APP_JS)
        for event in ('pass({ type: "boot", data: e.data })', 'pass({ type: "main", data: e.data })'):
            self.assertIn(event, APP_JS, "the holder passes every event on")
        self.assertIn('m.type === "boot" ? onBoot(m.data) : m.type === "main" ? onMain(m.data) : onLink(m.up)', APP_JS)
        self.assertIn("} else openStream(null);", APP_JS, "a browser with no Web Locks keeps a stream of its own")

    def test_a_click_says_sent_only_once_the_dash_has_it(self):
        answer = APP_JS[APP_JS.index("function answer("):APP_JS.index("// The dash's own calls")]
        self.assertLess(answer.index('say("Sending…", false)'), answer.index("post({ item, ...body })"))
        self.assertLess(answer.index("post({ item, ...body })"), answer.index("say(text, true)"), "the sent text after the dash answers")
        self.assertIn('say("Not sent: " + err.message, false, 15000)', answer)
        call = APP_JS[APP_JS.index("async function call("):APP_JS.index("const post = ")]
        self.assertIn("setTimeout(() => ctl.abort(), POST_WAIT)", call, "a POST the browser holds back is given up, and said so")
        self.assertIn("the dashboard didn't answer; it may have been saved", call, "a timeout cannot tell: it says so")
        self.assertIn("{ unsure: true }", call)
        self.assertIn("throw new Error(out.error || `the dashboard answered ${r.status}`);", call, "a refusal's own reason, never 'not sent'")
        self.assertIn('if (err.unsure) say("Not sent? " + err.message, false, 15000);', answer)
        self.assertIn('if (r.status === 403 && out.error === "reload the page" && !retried)', call)
        self.assertIn("await freshToken();\n    return call(url, body, true);", call, "a restarted dash's token, then once more")
        for route in ('const post = (body) => call("/api/action", body);', 'const postItem = (body) => call("/api/item", body);',
                      'await call("/api/session",'):
            self.assertIn(route, APP_JS)
        self.assertEqual(len(re.findall(r'method: "POST"', APP_JS)), 1, "every POST goes through call")


@contextlib.contextmanager
def mock_json(fn):
    real = server.Handler._json
    server.Handler._json = fn
    try:
        yield
    finally:
        server.Handler._json = real
