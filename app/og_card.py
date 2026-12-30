"""The share card, drawn per question.

The card was a static PNG with an example question baked into its mock
search box. Sharing a search put two different questions in front of the
reader -- "how did he turn $500 into $40 million?" printed in the image,
and the real one overlaid by X from og:title. It read as a mistake
because it was one.

So the box gets the question that was actually asked. Pillow rather than
a headless browser: the card is 1200x630 of flat shapes and four lines of
text, and the alternative is shipping Chrome in the image to draw it.

The two faces are the site's own, checked into demo/fonts because
python:3.12-slim has no fonts at all -- not even DejaVu. Both are OFL.
"""

from __future__ import annotations

import hashlib
import io
import unicodedata
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageColor, ImageDraw, ImageFont

_ROOT = Path(__file__).resolve().parent.parent
_FONTS = _ROOT / "demo" / "fonts"

W, H = 1200, 630
BG = (11, 14, 17)
PANEL = (18, 22, 28)
LINE = (35, 42, 51)
TEXT = (230, 232, 234)
MUTED = (138, 147, 158)
GREEN = (22, 199, 132)
INK = (4, 18, 12)

# Inter ships as a variable font; Pillow reaches the weights through the
# axes rather than separate files.
_INTER = _FONTS / "Inter-Variable.ttf"
_SERIF = _FONTS / "InstrumentSerif-Regular.ttf"


@lru_cache(maxsize=32)
def _inter(size: int, weight: int = 400) -> ImageFont.FreeTypeFont:
    font = ImageFont.truetype(str(_INTER), size)
    try:
        font.set_variation_by_axes([14.0, float(weight)])
    except OSError:                      # a static build, or no axes
        pass
    return font


@lru_cache(maxsize=8)
def _serif(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(_SERIF), size)


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, width: int,
          max_lines: int) -> list[str]:
    """Greedy wrap, with an ellipsis rather than a hard cut.

    A question arrives from a URL anybody can craft, so it can be one
    word of six hundred characters. Falling back to a character split
    keeps that from running off the card.
    """
    words, lines, current = text.split(), [], ""
    for word in words:
        trial = f"{current} {word}".strip()
        if draw.textlength(trial, font=font) <= width or not current:
            current = trial
            # One unbroken token wider than the card.
            while draw.textlength(current, font=font) > width and len(current) > 1:
                lines.append(current[:-1])
                current = current[-1:]
                if len(lines) >= max_lines:
                    break
        else:
            lines.append(current)
            current = word
        if len(lines) >= max_lines:
            break
    if current and len(lines) < max_lines:
        lines.append(current)
    if len(lines) == max_lines and current not in lines[-1:]:
        pass
    # Trim the tail if there is more text than room.
    joined = " ".join(lines)
    if len(joined) < len(text.strip()):
        last = lines[-1]
        while (lines and draw.textlength(last + "…", font=font) > width
               and len(last) > 1):
            last = last[:-1]
        lines[-1] = last.rstrip() + "…"
    return lines


def _rounded(draw, box, radius, fill=None, outline=None, width=1):
    draw.rounded_rectangle(box, radius=radius, fill=fill,
                           outline=outline, width=width)


def render(question: str | None = None) -> bytes:
    """A 1200x630 PNG. With a question, it sits in the search box."""
    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)

    # The glow the site carries. Pillow has no radial gradient, so it is
    # built from stacked translucent ellipses on their own layer --
    # compositing once keeps the falloff smooth instead of banding.
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    for i in range(30, 0, -1):
        r = 90 + i * 20
        gd.ellipse((W - 300 - r, -180 - r, W - 300 + r, -180 + r),
                   fill=(*GREEN, 5))
    img = Image.alpha_composite(img.convert("RGBA"), glow).convert("RGB")
    draw = ImageDraw.Draw(img)

    x = 76
    draw.text((x, 62), "MARKET", font=_inter(25, 800), fill=TEXT)
    bw = draw.textlength("MARKET ", font=_inter(25, 800))
    draw.text((x + bw, 62), "BUBBLE", font=_inter(25, 800), fill=GREEN)
    bw += draw.textlength("BUBBLE ", font=_inter(25, 800))
    draw.text((x + bw, 62), "· SEARCH", font=_inter(25, 800), fill=MUTED)

    head = _serif(72)
    draw.text((x, 122), "Ask the ", font=head, fill=TEXT)
    hw = draw.textlength("Ask the ", font=head)
    draw.text((x + hw, 122), "Market Bubble", font=head, fill=GREEN)
    hw += draw.textlength("Market Bubble ", font=head)
    draw.text((x + hw, 122), "broadcast", font=head, fill=TEXT)
    draw.text((x, 206), "anything.", font=head, fill=TEXT)

    # The search box. Green border when it holds a real question, so the
    # card reads as the product mid-use rather than a screenshot of an
    # empty page.
    top, bottom = 320, 404
    box_w = W - x * 2
    asked = (question or "").strip()
    _rounded(draw, (x, top, x + box_w, bottom), 18, fill=PANEL,
             outline=GREEN if asked else LINE, width=2)

    btn_w = 168
    _rounded(draw, (x + box_w - btn_w, top, x + box_w, bottom), 18, fill=GREEN)
    bf = _inter(26, 700)
    draw.text((x + box_w - btn_w + (btn_w - draw.textlength("Search", font=bf)) / 2,
               top + (bottom - top - 30) / 2), "Search", font=bf, fill=INK)

    qf = _inter(28, 500)
    inner = box_w - btn_w - 64
    if asked:
        lines = _wrap(draw, asked, qf, inner, 2)
        y = top + (bottom - top - len(lines) * 36) / 2
        for line in lines:
            draw.text((x + 30, y), line, font=qf, fill=TEXT)
            y += 36
    else:
        draw.text((x + 30, top + 26),
                  "e.g. what did they say about liquidation?",
                  font=qf, fill=(96, 105, 116))

    sub = ("Answered from the transcripts, with the moment it was said."
           if asked else
           "Search every episode by meaning — and jump to the exact moment.")
    draw.text((x, 440), sub, font=_inter(25), fill=MUTED)

    bx = x
    for label in ("▶ jumps to the timestamp", "no login", "open source"):
        f = _inter(21, 600)
        tw = draw.textlength(label, font=f)
        _rounded(draw, (bx, 508, bx + tw + 40, 556), 24,
                 outline=(24, 78, 60), width=2)
        draw.text((bx + 20, 519), label, font=f, fill=GREEN)
        bx += tw + 56

    out = io.BytesIO()
    img.save(out, format="PNG", optimize=True)
    return out.getvalue()


def _fit(draw, text: str, face, size: int, width: int, floor: int):
    """The largest size down to `floor` at which `text` fits on one line."""
    while size > floor and draw.textlength(text, font=face(size)) > width:
        size -= 2
    return face(size)


def _one_line(text: object) -> str:
    """Text as one line with nothing in it a font cannot draw. Pillow
    will not measure a string with a line break in it at all."""
    kept = "".join(c if c.isprintable() else " " for c in str(text or ""))
    return " ".join(kept.split())


def render_guest(name: str, role: str, when: str, quote: str) -> bytes:
    """A 1200x630 PNG for one guest's page: the name, what the show's
    banner called them, the day, and the line they are introduced by."""
    name, role, when, quote = (_one_line(v) for v in (name, role, when, quote))
    img = Image.new("RGB", (W, H), BG)
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    for i in range(30, 0, -1):
        r = 90 + i * 20
        gd.ellipse((W - 300 - r, -180 - r, W - 300 + r, -180 + r),
                   fill=(*GREEN, 5))
    img = Image.alpha_composite(img.convert("RGBA"), glow).convert("RGB")
    draw = ImageDraw.Draw(img)

    x, wide = 76, W - 152
    brand = _inter(25, 800)
    draw.text((x, 62), "MARKET", font=brand, fill=TEXT)
    bw = draw.textlength("MARKET ", font=brand)
    draw.text((x + bw, 62), "BUBBLE", font=brand, fill=GREEN)
    bw += draw.textlength("BUBBLE ", font=brand)
    draw.text((x + bw, 62), "· GUESTS", font=brand, fill=MUTED)

    # A name arrives from a file a person wrote, but it is still drawn to
    # fit: one long handle should shrink, not run off the card.
    head = _fit(draw, name, _serif, 92, wide, 48)
    draw.text((x, 118), _wrap(draw, name, head, wide, 1)[0] if name else "",
              font=head, fill=TEXT)

    under = _inter(25)
    y = 232
    if role:
        title = _wrap(draw, role, under, wide - 360, 1)[0]
        draw.text((x, y), title, font=under, fill=GREEN)
        rw = draw.textlength(title + "  ", font=under)
        draw.text((x + rw, y), f"·  {when}" if when else "", font=under, fill=MUTED)
    elif when:
        draw.text((x, y), f"On the show {when}", font=under, fill=MUTED)

    # The line, in the reading face, behind a rule in the show's green.
    # Set smaller before it is cut short: a guest's sentence with its end
    # missing reads as a different sentence.
    words = f"\u201c{quote}\u201d" if quote else ""
    said, lines, pitch = _serif(43), [], 54
    for size, rows, step in ((43, 4, 54), (37, 5, 47), (32, 6, 41)):
        said, pitch = _serif(size), step
        lines = _wrap(draw, words, said, wide - 34, rows) if words else []
        if not lines or not lines[-1].endswith("…"):
            break
    top = 300
    if lines:
        draw.rectangle((x, top + 8, x + 4, top + len(lines) * pitch - 2), fill=GREEN)
        for line in lines:
            draw.text((x + 30, top), line, font=said, fill=(223, 227, 230))
            top += pitch

    foot = _inter(21, 600)
    draw.line((x, 556, x + wide, 556), fill=LINE, width=2)
    draw.text((x, 576), "word for word  ·  linked to the second", font=foot, fill=MUTED)
    site = "search.lexthedev.com/guests"
    draw.text((x + wide - draw.textlength(site, font=foot), 576), site,
              font=foot, fill=MUTED)

    out = io.BytesIO()
    img.save(out, format="PNG", optimize=True)
    return out.getvalue()


def render_first(question: str, who: str, when: str, quote: str) -> bytes:
    """A 1200x630 PNG for one "who said it first" page: the question, the
    show that had it, the day, and the words."""
    question, who, when, quote = (_one_line(v) for v in (question, who, when, quote))
    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)

    x, wide = 76, W - 152
    brand = _inter(25, 800)
    draw.text((x, 62), "MARKET", font=brand, fill=TEXT)
    bw = draw.textlength("MARKET ", font=brand)
    draw.text((x + bw, 62), "BUBBLE", font=brand, fill=GREEN)
    bw += draw.textlength("BUBBLE ", font=brand)
    draw.text((x + bw, 62), "· WHO SAID IT FIRST", font=brand, fill=MUTED)

    # One line when it fits at a size worth reading, else two.
    head = _fit(draw, question, _serif, 84, wide, 60)
    lines = _wrap(draw, question, head, wide, 2)
    y = 122
    for line in lines:
        draw.text((x, y), line, font=head, fill=TEXT)
        y += int(head.size * 1.08)

    # The answer, the biggest thing on the card after the question.
    y += 34
    named = _fit(draw, who, lambda size: _inter(size, 700), 42, wide, 26)
    draw.text((x, y), _wrap(draw, who, named, wide, 1)[0], font=named, fill=GREEN)
    y += int(named.size * 1.35)
    draw.text((x, y), when, font=_inter(28), fill=TEXT)
    y += 62

    room = max(1, min(3, (540 - y) // 42))
    said = _serif(32)
    words = _wrap(draw, f"\u201c{quote}\u201d", said, wide - 34, room) if quote else []
    if words:
        draw.rectangle((x, y + 6, x + 4, y + len(words) * 42 - 4), fill=LINE)
    for line in words:
        draw.text((x + 30, y), line, font=said, fill=(201, 206, 211))
        y += 42

    foot = _inter(21, 600)
    draw.line((x, 556, x + wide, 556), fill=LINE, width=2)
    draw.text((x, 576), "every show's first mention, dated", font=foot, fill=MUTED)
    site = "search.lexthedev.com/first"
    draw.text((x + wide - draw.textlength(site, font=foot), 576), site, font=foot, fill=MUTED)

    out = io.BytesIO()
    img.save(out, format="PNG", optimize=True)
    return out.getvalue()


def _drawable(text: object) -> str:
    """One line without emoji, which neither face has and which would be
    drawn as empty boxes."""
    kept = "".join(" " if ord(c) > 0xFFFF or unicodedata.category(c) in ("So", "Sk", "Mn", "Cf")
                   else c for c in str(text or ""))
    return _one_line(kept)


def render_post(when: str, kind: str, words: str, *, by: str = "Ansem on X",
                accent: str | None = None, site: str = "search.lexthedev.com/posts") -> bytes:
    """A 1200x630 PNG for one of his posts: his words, as big as they fit,
    and the day he wrote them. `accent` is the colour of whose posts they
    are."""
    lit = ImageColor.getrgb(accent) if accent else GREEN
    when, kind, words = _drawable(when), _drawable(kind), _drawable(words)
    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)

    x, wide = 76, W - 152
    brand = _inter(25, 800)
    draw.text((x, 62), "MARKET", font=brand, fill=TEXT)
    bw = draw.textlength("MARKET ", font=brand)
    draw.text((x + bw, 62), "BUBBLE", font=brand, fill=GREEN)
    bw += draw.textlength("BUBBLE ", font=brand)
    draw.text((x + bw, 62), "· HIS POSTS", font=brand, fill=MUTED)

    # The largest size the whole post fits at. Cut short only at the last.
    quote = f"\u201c{words}\u201d" if words else ""
    said, lines, pitch = _serif(72), [], 78
    for size, rows, step in ((72, 3, 78), (56, 4, 64), (44, 5, 52), (34, 7, 42)):
        said, pitch = _serif(size), step
        lines = _wrap(draw, quote, said, wide - 34, rows) if quote else []
        if not lines or not lines[-1].endswith("…"):
            break
    y = 140 + max(0, (300 - len(lines) * pitch) // 2)
    if lines:
        draw.rectangle((x, y + 8, x + 4, y + len(lines) * pitch - 4), fill=lit)
    for line in lines:
        draw.text((x + 30, y), line, font=said, fill=TEXT)
        y += pitch

    name = _inter(28, 700)
    draw.text((x, 486), by, font=name, fill=lit)
    bw = draw.textlength(f"{by}  ", font=name)
    draw.text((x + bw, 486), "·  ".join(v for v in (f"{when}  ", kind) if v.strip()).rstrip(),
              font=_inter(28), fill=TEXT)

    foot = _inter(21, 600)
    draw.line((x, 556, x + wide, 556), fill=LINE, width=2)
    draw.text((x, 576), "as he wrote it, with its date", font=foot, fill=MUTED)
    draw.text((x + wide - draw.textlength(site, font=foot), 576), site, font=foot, fill=MUTED)

    out = io.BytesIO()
    img.save(out, format="PNG", optimize=True)
    return out.getvalue()


def etag(question: str | None) -> str:
    """Stable per question, so a crawler that has seen it does not refetch."""
    return hashlib.sha256((question or "").encode()).hexdigest()[:16]
