"""The History pages: every HQ conversation (`/hq`), searchable, and one of them in full (`/hq/<session>`), from the hq_history
capability. Rendered here, with no script of their own: a search is a GET, so a result is a link that can be kept."""
from urllib.parse import quote

from athena.caps.dash import markdown
from athena.caps.dash.page import e, f0, iso

TITLE = "HQ history · athena"


def _when(history, ts, short=False) -> str:
    """The date as words; app.js turns a <time data-ts> into "3 h ago", so that one only goes beside it, never in its place."""
    text = e(history.when(ts))
    return f'{text} <time class="ago" datetime="{iso(ts)}" data-ts="{f0(ts)}"></time>' if ts and not short else text


def _search_form(q, messages) -> str:
    checked = " checked" if messages else ""
    return ('<form class="hq-search" action="/hq" role="search">'
            f'<input type="search" name="q" value="{e(q)}" placeholder="Search every HQ conversation" aria-label="Search every HQ conversation" '
            'autocomplete="off">'
            f'<label class="rule"><input type="checkbox" name="messages" value="1"{checked}>with messages from the watch and workers</label>'
            '<button type="submit" class="pill">Search</button></form>\n')


def _row(history, meta) -> str:
    counts = meta.get("counts") or {}
    live = ' <span class="label">running</span>' if meta.get("live") else ""
    rotated = " · rotated" if meta.get("ended_by") == "rotation" else ""
    return (f'<li class="hq-row"><p class="line"><span class="n">{meta["n"]}</span>'
            f'<a href="/hq/{e(meta["session"])}">{e(meta.get("first") or "(nothing said)")}</a>{live}</p>'
            f'<p class="meta"><span>{_when(history, meta.get("started"))}</span><span>{e(history.lasted(meta))}</span>'
            f'<span>{counts.get("you", 0)} from you</span><span>{counts.get("hq", 0)} from HQ</span>'
            f'<span>{e(meta["session"][:8])}{rotated}</span></p></li>')


def list_main(history, root, q="", messages=False) -> str:
    """Every conversation, newest first; with `q`, the turns that hold it instead, by conversation."""
    q = q.strip()
    head = ('<p class="back"><a href="/">← all items</a></p>\n<section class="group hq-history" aria-labelledby="h-hq">\n')
    if not q:
        rows = history.conversations(root)
        body = f'<ul class="hq-list">{"".join(_row(history, m) for m in rows)}</ul>' if rows else \
            '<p class="empty">No HQ conversations yet.</p>'
        return (f'{head}<h2 id="h-hq">HQ history <span class="count">{len(rows)}</span></h2>\n{_search_form(q, messages)}{body}\n'
                '<p class="hint">Also from a terminal: <code>athena hq history</code>, <code>athena hq show N</code>.</p>\n</section>\n')
    found = history.search(q, root, messages=messages)
    groups, order = {}, []
    for meta, i, turn in found:
        if meta["session"] not in groups:
            groups[meta["session"]] = (meta, [])
            order.append(meta["session"])
        groups[meta["session"]][1].append((i, turn))
    extra = "&messages=1" if messages else ""
    parts = []
    for session in order:
        meta, hits = groups[session]
        link = f'/hq/{e(session)}?q={e(quote(q))}{extra}'
        items = "".join(f'<li><a href="{link}#t{i}"><span class="who {e(t["who"])}">{e(history.who_of(t))}</span> '
                        f'{_when(history, t["ts"], short=True)}: {e(history.snippet(t["text"], q))}</a></li>' for i, t in hits)
        parts.append(f'<section class="hq-hits"><h3><a href="{link}">{meta["n"]} · {_when(history, meta.get("started"))}</a> '
                     f'<span class="count">{len(hits)}</span></h3><ul>{items}</ul></section>')
    body = "".join(parts) or f'<p class="empty">No turn holds &quot;{e(q)}&quot;.</p>'
    return (f'{head}<h2 id="h-hq">HQ history <span class="count">{len(found)} turns</span></h2>\n{_search_form(q, messages)}'
            f'<p class="back"><a href="/hq">← every conversation</a></p>{body}\n</section>\n')


def conversation_main(history, root, meta, q="", messages=False) -> str:
    """One conversation in full: the human's turns and HQ's, each its own anchor (#t<n>); with `messages`, what the watch and workers
    sent it too; with `q`, the turns holding it marked. The handoff it left comes first, folded."""
    said = history.read(meta, root)
    q = q.strip()
    params = ([f"q={quote(q)}"] if q else []) + ([] if messages else ["messages=1"])
    toggle = (f'<a class="pill" href="/hq/{e(meta["session"])}{e("?" + "&".join(params)) if params else ""}">'
              f'{"Hide" if messages else "Show"} tool calls and messages from the watch and workers</a>')
    counts = meta.get("counts") or {}
    facts = (f'<p class="facts"><span>{_when(history, meta.get("started"))} to {_when(history, meta.get("ended"))}</span>'
             f'<span>{e(history.lasted(meta))}</span><span>{counts.get("you", 0)} from you, {counts.get("hq", 0)} from HQ</span>'
             f'<span><code>{e(meta["session"])}</code></span>'
             + ('<span class="state">running now</span>' if meta.get("live") else
                f'<span>full conversation: <code>athena hq resume {meta["n"]}</code></span>') + '</p>')
    handoff = history.handoff_text(meta, root)
    folded = (f'<details class="handoff"><summary>The handoff it left for the next HQ</summary><div class="md">{markdown.render(handoff)}</div>'
              '</details>\n') if handoff else ""
    hits = 0
    turns = []
    for i, turn in enumerate(said):
        if turn["who"] in history.QUIET and not messages:
            continue
        hit = bool(q) and history.matches(turn, q)
        hits += hit
        if turn["who"] == "tool":
            turns.append(f'<li id="t{i}" class="turn tool{" hit" if hit else ""}"><code>{e(turn["text"])}</code></li>')
            continue
        stamp = _when(history, turn["ts"]) if turn["ts"] else ""
        turns.append(f'<li id="t{i}" class="turn {e(turn["who"])}{" hit" if hit else ""}"><p class="who">'
                     f'<a href="#t{i}">{e(history.who_of(turn))}</a> {stamp}</p>'
                     f'<div class="md">{markdown.render(_linked_images(history, root, meta["session"], turn))}</div></li>')
    found = f'<p class="hint">{hits} turns hold &quot;{e(q)}&quot;, marked.</p>' if q else ""
    body = f'<ol class="turns">{"".join(turns)}</ol>' if turns else '<p class="empty">Nothing was said.</p>'
    back = f'/hq?q={e(quote(q))}' if q else "/hq"
    return (f'<p class="back"><a href="{back}">← HQ history</a></p>\n<article class="view hq-conversation">\n'
            f'<h1>HQ conversation {meta["n"]}</h1>\n{facts}\n<p class="tools">{toggle}</p>\n{found}{folded}{body}\n</article>\n')


def _linked_images(history, root, session, turn) -> str:
    """A turn's text with each `[Image #n]` the history kept made a link to it."""
    def link(found):
        n = found.group(1)
        return f"[Image #{n}](/hq/{session}/image/{n})" if history.image_path(session, turn, n, root) else found.group(0)
    return history._IMAGE.sub(link, turn["text"]) if turn.get("images") else turn["text"]


def page(p, main, scheme, token, boot) -> str:
    return f'{p.head(TITLE, scheme, token, boot, here="hq")}\n<main class="full hq">{main}</main>\n{p.foot(boot)}'
