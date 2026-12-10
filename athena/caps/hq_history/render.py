"""A conversation drawn for a terminal as Claude Code draws one: the human's turns as `>` prompts on a shaded band, HQ's as `●`
paragraphs with their Markdown formatted (bold, italics, code, headings, lists, quotes, tables), a link as its text and
clickable (an OSC 8 hyperlink, which Rex opens), `[Image #n]` as a link to the image the human pasted, each tool call as one
dim `⎿` line, and what other sessions sent as one dim line each.

A line is a list of spans, (text, style, link), until `ansi` writes it: wrapping and the search's marks count visible
characters only, so an escape sequence never breaks a line early or a mark lands in the wrong place."""
import re
import time
import unicodedata

ESC = "\x1b"
STYLES = {"bold": "1", "dim": "2", "italic": "3", "under": "4", "strike": "9", "reverse": "7",
          "code": "38;5;146", "link": "38;5;75", "you": "38;5;252", "accent": "38;5;209", "bullet": "38;5;252",
          "band": "48;5;236", "hit": "48;5;58", "muted": "38;5;245"}
FOLD_CHARS = 160

_FENCE = re.compile(r"^\s*(```|~~~)")
_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_ITEM = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$")
_QUOTE = re.compile(r"^\s*>\s?(.*)$")
_RULE = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$")
_TABLE = re.compile(r"^\s*\|.*\|\s*$")
_TABLE_RULE = re.compile(r"^\s*\|?(\s*:?-{2,}:?\s*\|)+\s*:?-*:?\s*\|?\s*$")
_INLINE = re.compile(
    r"(?P<code>`+)(?P<code_body>.+?)(?P=code)"
    r"|!?\[(?P<link_text>[^\]\n]+)\]\((?P<link_url>[^)\s]+)(?:\s+\"[^\"]*\")?\)"
    r"|\[Image #(?P<image>\d+)\]"
    r"|<(?P<auto>https?://[^>\s]+)>"
    r"|(?P<url>https?://[^\s<>()\[\]]+(?:\([^\s<>()]*\)[^\s<>()\[\]]*)*)"
    r"|(?P<bold>\*\*|__)(?P<bold_body>.+?)(?P=bold)"
    r"|~~(?P<strike_body>.+?)~~"
    r"|(?<![\w*])\*(?P<em_body>[^*\s](?:[^*]*[^*\s])?)\*(?!\*)"
    r"|(?<![\w_])_(?P<em2_body>[^_\s](?:[^_]*[^_\s])?)_(?![\w_])")
_TRAILING = ".,;:!?'\""


def width_of(text) -> int:
    """Columns a string takes: wide and full-width characters two, combining marks and variation selectors none."""
    total = 0
    for ch in text:
        if unicodedata.combining(ch) or ch in "‍︎️":
            continue
        total += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return total


def inline(text, style=(), images=None) -> list:
    """Spans of one line of Markdown text. `images`: {n: file url} for `[Image #n]`."""
    spans, at = [], 0
    for found in _INLINE.finditer(text):
        if found.start() > at:
            spans.append((text[at:found.start()], tuple(style), None))
        at = found.end()
        g = found.groupdict()
        if g["code"]:
            spans.append((g["code_body"], tuple(style) + ("code",), None))
        elif g["link_text"] is not None:
            spans += [(t, s + ("link", "under"), g["link_url"]) for t, s, _ in inline(g["link_text"], style, images)]
        elif g["image"]:
            url = (images or {}).get(g["image"])
            spans.append((f"[Image #{g['image']}]", tuple(style) + (("link", "under") if url else ("muted",)), url))
        elif g["auto"] or g["url"]:
            url = g["auto"] or g["url"]
            kept = url.rstrip(_TRAILING)
            spans.append((kept, tuple(style) + ("link", "under"), kept))
            if len(kept) < len(url):
                spans.append((url[len(kept):], tuple(style), None))
        elif g["bold"]:
            spans += inline(g["bold_body"], tuple(style) + ("bold",), images)
        elif g["strike_body"] is not None:
            spans += inline(g["strike_body"], tuple(style) + ("strike",), images)
        else:
            spans += inline(g["em_body"] or g["em2_body"], tuple(style) + ("italic",), images)
    if at < len(text):
        spans.append((text[at:], tuple(style), None))
    return spans


def wrap(spans, width, first="", rest=None, lead_style=()) -> list:
    """Lines of spans no wider than `width`: `first` leads the first line and `rest` (as wide, blank by default) every other one.
    Words break at spaces; a word wider than a line is cut."""
    rest = " " * width_of(first) if rest is None else rest
    room = max(1, width - width_of(first))
    words = []
    for text, style, link in spans:
        for piece in re.split(r"( +)", text):
            if piece:
                words.append((piece, style, link))
    lines, line, used = [], [(first, tuple(lead_style), None)] if first else [], 0
    for text, style, link in words:
        size = width_of(text)
        if text.isspace():
            if used and used + size <= room:
                line.append((text, style, link))
                used += size
            continue
        while size > room:
            if used:
                lines.append(_trim(line))
                line, used = [(rest, tuple(lead_style), None)] if rest else [], 0
                room = max(1, width - width_of(rest))
            cut = _cut(text, room)
            line.append((text[:cut], style, link))
            lines.append(line)
            line, used = [(rest, tuple(lead_style), None)] if rest else [], 0
            room = max(1, width - width_of(rest))
            text, size = text[cut:], width_of(text[cut:])
        if used + size > room:
            lines.append(_trim(line))
            line, used = [(rest, tuple(lead_style), None)] if rest else [], 0
            room = max(1, width - width_of(rest))
        line.append((text, style, link))
        used += size
    lines.append(_trim(line))
    return lines


def _cut(text, room) -> int:
    used = 0
    for i, ch in enumerate(text):
        used += width_of(ch)
        if used > room:
            return max(1, i)
    return len(text)


def _trim(line) -> list:
    while line and line[-1][0].isspace() and len(line) > 1:
        line = line[:-1]
    return line


def markdown(text, width, images=None) -> list:
    """A Markdown text as lines of spans, `width` columns wide."""
    lines, code, table = [], None, []

    def flush_table():
        if table:
            lines.extend(_table(table, width, images))
            table.clear()

    for raw in text.splitlines() or [""]:
        if code is not None:
            if _FENCE.match(raw):
                code = None
            else:
                lines += wrap([(raw.expandtabs(4), ("code",), None)], width, "  ", "  ")
            continue
        if _TABLE.match(raw):
            table.append(raw)
            continue
        flush_table()
        if _FENCE.match(raw):
            code = raw
            continue
        heading, item, quote = _HEADING.match(raw), _ITEM.match(raw), _QUOTE.match(raw)
        if heading:
            lines += wrap(inline(heading.group(2), ("bold",) + (("under",) if len(heading.group(1)) <= 2 else ()), images), width)
        elif _RULE.match(raw):
            lines.append([("─" * max(1, width), ("dim",), None)])
        elif item:
            marker = "•" if item.group(2) in "-*+" else item.group(2)
            lead = item.group(1) + marker + " "
            lines += wrap(inline(item.group(3), (), images), width, lead, " " * width_of(lead))
        elif quote:
            lines += wrap(inline(quote.group(1), ("dim",), images), width, "│ ", "│ ", ("dim",))
        else:
            lines += wrap(inline(raw.rstrip(), (), images), width)
    flush_table()
    return lines


def _table(rows, width, images) -> list:
    """A Markdown table with its columns lined up, or each row wrapped as text when they can't fit."""
    cells = [[c.strip() for c in row.strip().strip("|").split("|")] for row in rows if not _TABLE_RULE.match(row)]
    if not cells:
        return []
    count = max(len(r) for r in cells)
    spans = [[inline(c, ("bold",) if i == 0 else (), images) for c in r + [""] * (count - len(r))] for i, r in enumerate(cells)]
    sizes = [max(width_of("".join(t for t, _, _ in row[c])) for row in spans) for c in range(count)]
    if sum(sizes) + 3 * (count - 1) > width:
        return [line for row in spans for line in wrap([s for cell in row for s in cell + [(" │ ", ("dim",), None)]][:-1], width)]
    out = []
    for row in spans:
        line = []
        for c, cell in enumerate(row):
            line += cell + [(" " * (sizes[c] - width_of("".join(t for t, _, _ in cell))), (), None)]
            if c < count - 1:
                line.append((" │ ", ("dim",), None))
        out.append(line)
    return out


def turn_lines(turn, width, images=None, unfold=False) -> list:
    """One turn as Claude Code shows it. `unfold`: a message from another session, or a tool call, in full."""
    stamp = time.strftime("%H:%M", time.localtime(turn["ts"])) if turn.get("ts") else ""
    who = turn["who"]
    if who == "you":
        body = []
        for i, raw in enumerate(turn["text"].splitlines() or [""]):
            body += wrap(inline(raw, ("you",), images), width - 1, "> " if i == 0 else "  ", "  ", ("muted",))
        if stamp and body:
            free = width - sum(width_of(t) for t, _, _ in body[0])
            if free > len(stamp) + 2:
                body[0] = body[0] + [(" " * (free - len(stamp) - 1), (), None), (stamp, ("muted",), None)]
        return [[(t, s + ("band",), link) for t, s, link in line] + [(" " * max(0, width - sum(width_of(t) for t, _, _ in line)),
                                                                     ("band",), None)] for line in body]
    if who == "hq":
        lines = markdown(turn["text"], width - 2, images)
        out = []
        for i, line in enumerate(lines):
            out.append([("● " if i == 0 else "  ", ("bullet",) if i == 0 else (), None)] + line)
        return out
    if who == "tool":
        return wrap([(turn["text"], ("dim",), None)], width, "  ⎿ ", "    ", ("dim",))
    sender = turn.get("from") or "another session"
    text = turn["text"] if unfold else " ".join(turn["text"].split())
    if not unfold and width_of(text) > FOLD_CHARS:
        text = text[:FOLD_CHARS] + "…"
    head = [(f"Message from @{sender}: ", ("dim", "bold"), None)]
    if unfold:
        return wrap(head, width, "› ", "  ", ("dim",)) + [[("  ", (), None)] + line for line in markdown(text, width - 2, images)]
    return wrap(head + [(text, ("dim",), None)], width, "› ", "  ", ("dim",))


def tool_run(run, width) -> list:
    """Tool calls in a row, folded to one dim line as Claude Code folds them: how many, and the first few."""
    names = ", ".join(t["text"] for t in run)
    head = f"Ran {len(run)} tool call{'s' if len(run) > 1 else ''}: "
    room = max(1, width - 4 - width_of(head))
    if width_of(names) > room:
        names = names[:_cut(names, room - 1)] + "…"
    return [[("  ⎿ ", ("dim",), None), (head, ("dim", "bold"), None), (names, ("dim",), None)]]


def conversation(said, width, images=None, unfold=False, show_quiet=True) -> list:
    """(lines, starts): every turn's lines with a blank line between turns, as Claude Code spaces them, and the line each turn
    starts on (None for one not shown). `images(turn)`: that turn's {n: url}. `show_quiet`: show tool calls and other sessions'
    messages at all; `unfold`: in full, one tool call a line."""
    lines, starts, i = [], [None] * len(said), 0
    while i < len(said):
        turn = said[i]
        if turn["who"] in ("tool", "from") and not show_quiet:
            i += 1
            continue
        if lines:
            lines.append([])
        if turn["who"] == "tool":
            j = i
            while j < len(said) and said[j]["who"] == "tool":
                starts[j] = len(lines)
                j += 1
            lines += [line for t in said[i:j] for line in turn_lines(t, width)] if unfold else tool_run(said[i:j], width)
            i = j
            continue
        starts[i] = len(lines)
        lines += turn_lines(turn, width, images(turn) if images else None, unfold)
        i += 1
    return lines or [[("(nothing said)", ("dim",), None)]], starts


def plain(line) -> str:
    return "".join(text for text, _, _ in line)


def _sgr(style) -> str:
    codes = [STYLES[s] for s in style if s in STYLES]
    return f"{ESC}[{';'.join(codes)}m" if codes else ""


def ansi(line, width=None, mark=None) -> str:
    """A line of spans as the terminal is sent it, padded to `width`; `mark` puts the hit style on the spans holding it."""
    out, used = [], 0
    needle = (mark or "").lower()
    for text, style, link in line:
        if width is not None and used >= width:
            break
        if width is not None and used + width_of(text) > width:
            text = text[:_cut(text, width - used)]
        used += width_of(text)
        if needle and needle in text.lower():
            style = tuple(style) + ("hit",)
        piece = f"{_sgr(style)}{text}{ESC}[0m" if style else text
        if link:
            piece = f"{ESC}]8;;{link}{ESC}\\{piece}{ESC}]8;;{ESC}\\"
        out.append(piece)
    if width is not None and used < width:
        out.append(" " * (width - used))
    return "".join(out)
