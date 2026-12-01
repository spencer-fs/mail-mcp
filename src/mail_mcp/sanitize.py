"""Turn email content into plain text, leaving out what a person reading it would not see.

Email is untrusted input. Text that is invisible in a mail client (hidden elements, tiny
or transparent type, white-on-white, off-screen boxes, invisible Unicode) is a way to
address the model behind the reader's back, so it is removed before anything is returned.

This is a heuristic, not a browser. Where the parser cannot tell, it removes. It models
what a desktop mail client with a 1200px-wide light-mode window would show.
"""

from __future__ import annotations

import colorsys
import re
import time
import unicodedata
from dataclasses import dataclass
from html.parser import HTMLParser

MIN_FONT_PX = 6.0
MIN_CONTRAST = 1.25
MIN_ALPHA = 0.1
VIEWPORT_PX = 1200.0
ROOT_FONT_PX = 16.0
MAX_LINK_CHARS = 200

# Bounds that keep a deliberately malformed message from tying the server up.
RENDER_SECONDS = 8.0          # wall-clock budget for rendering one HTML part
MAX_CSS_CHARS = 300_000       # style-sheet text considered per message
MAX_CSS_RULES = 5_000
MAX_STYLE_ATTR_CHARS = 10_000
MAX_CSS_VALUE_CHARS = 300

QUOTE_OPEN = ""
QUOTE_CLOSE = ""


@dataclass
class Report:
    hidden_elements: int = 0   # elements removed because they would not be visible
    hidden_chars: int = 0      # characters of text inside them
    invisible_chars: int = 0   # zero-width, direction-override, tag and similar characters removed
    images: int = 0

    def add(self, other: "Report") -> None:
        self.hidden_elements += other.hidden_elements
        self.hidden_chars += other.hidden_chars
        self.invisible_chars += other.invisible_chars
        self.images += other.images

    def as_dict(self) -> dict:
        return {
            "hidden_elements_removed": self.hidden_elements,
            "hidden_text_chars_removed": self.hidden_chars,
            "invisible_chars_removed": self.invisible_chars,
            "images_not_shown": self.images,
        }


# --------------------------------------------------------------------------- Unicode

# Letters that render as blank space and have been used to smuggle text.
_BLANK_LETTERS = {0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0}


class _CleanTable(dict):
    """Translation table built lazily: delete invisible characters, normalise odd spaces."""

    def __missing__(self, cp: int):
        ch = chr(cp)
        if ch in "\n\t":
            out = cp
        else:
            category = unicodedata.category(ch)
            if (
                category in ("Cc", "Cf", "Cs", "Co")
                or cp in _BLANK_LETTERS
                or 0xFE00 <= cp <= 0xFE0E          # variation selectors (U+FE0F, emoji style, is kept)
                or 0x180B <= cp <= 0x180F
                or 0xE0100 <= cp <= 0xE01EF
            ):
                out = None
            elif category == "Zs":
                out = " "
            elif category in ("Zl", "Zp"):
                out = "\n"
            else:
                out = cp
        self[cp] = out
        return out


_CLEAN = _CleanTable()


def clean_text(text: str) -> tuple[str, int]:
    """Remove invisible characters. Returns the cleaned text and how many were removed."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = text.translate(_CLEAN)
    return cleaned, len(text) - len(cleaned)


def clean_line(text: str, max_len: int = 500) -> str:
    """Clean a single-line field (subject, name, filename) and bound its length."""
    cleaned, _ = clean_text(text or "")
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1] + "…"
    return cleaned


# --------------------------------------------------------------------------- CSS values

_NAMED = {
    "white": (255, 255, 255), "black": (0, 0, 0), "red": (255, 0, 0), "green": (0, 128, 0),
    "blue": (0, 0, 255), "yellow": (255, 255, 0), "gray": (128, 128, 128), "grey": (128, 128, 128),
    "silver": (192, 192, 192), "maroon": (128, 0, 0), "navy": (0, 0, 128), "purple": (128, 0, 128),
    "teal": (0, 128, 128), "olive": (128, 128, 0), "lime": (0, 255, 0), "aqua": (0, 255, 255),
    "cyan": (0, 255, 255), "fuchsia": (255, 0, 255), "magenta": (255, 0, 255), "orange": (255, 165, 0),
    "snow": (255, 250, 250), "ivory": (255, 255, 240), "ghostwhite": (248, 248, 255),
    "whitesmoke": (245, 245, 245), "floralwhite": (255, 250, 240), "azure": (240, 255, 255),
    "mintcream": (245, 255, 250), "aliceblue": (240, 248, 255), "honeydew": (240, 255, 240),
    "seashell": (255, 245, 238), "lavenderblush": (255, 240, 245), "oldlace": (253, 245, 230),
    "linen": (250, 240, 230), "beige": (245, 245, 220), "lightyellow": (255, 255, 224),
    "lightcyan": (224, 255, 255), "cornsilk": (255, 248, 220), "gainsboro": (220, 220, 220),
    "lightgray": (211, 211, 211), "lightgrey": (211, 211, 211), "darkgray": (169, 169, 169),
    "darkgrey": (169, 169, 169), "dimgray": (105, 105, 105), "dimgrey": (105, 105, 105),
}
_HEX = re.compile(r"^#?([0-9a-f]{3}|[0-9a-f]{4}|[0-9a-f]{6}|[0-9a-f]{8})$")
_FUNC = re.compile(r"^(rgba?|hsla?)\(([^)]*)\)$")
_NUM = re.compile(r"-?\d*\.?\d+")

Color = tuple[float, float, float, float]


def parse_color(value: str | None, allow_bare_hex: bool = False) -> Color | None:
    if not value:
        return None
    v = value.strip().lower()
    if v == "transparent":
        return (0.0, 0.0, 0.0, 0.0)
    if v in _NAMED:
        r, g, b = _NAMED[v]
        return (float(r), float(g), float(b), 1.0)
    m = _HEX.match(v)
    if m and (v.startswith("#") or allow_bare_hex):
        digits = m.group(1)
        if len(digits) in (3, 4):
            digits = "".join(c * 2 for c in digits)
        r, g, b = (int(digits[i:i + 2], 16) for i in (0, 2, 4))
        alpha = int(digits[6:8], 16) / 255 if len(digits) == 8 else 1.0
        return (float(r), float(g), float(b), alpha)
    m = _FUNC.match(v)
    if m:
        kind, body = m.group(1), m.group(2)
        tokens = [t for t in re.split(r"[\s,/]+", body.strip()) if t]
        if len(tokens) < 3:
            return None
        try:
            alpha = 1.0
            if len(tokens) >= 4:
                alpha = float(tokens[3].rstrip("%")) / (100 if tokens[3].endswith("%") else 1)
            if kind.startswith("rgb"):
                parts = [
                    float(t.rstrip("%")) * 2.55 if t.endswith("%") else float(t)
                    for t in tokens[:3]
                ]
                r, g, b = (max(0.0, min(255.0, p)) for p in parts)
            else:
                hue = float(re.sub(r"[a-z]+$", "", tokens[0])) % 360 / 360
                sat = float(tokens[1].rstrip("%")) / 100
                light = float(tokens[2].rstrip("%")) / 100
                r, g, b = (c * 255 for c in colorsys.hls_to_rgb(hue, light, sat))
            return (r, g, b, max(0.0, min(1.0, alpha)))
        except ValueError:
            return None
    return None


_COLOR_TOKEN = re.compile(r"#[0-9a-f]{3,8}\b|(?:rgba?|hsla?)\([^)]*\)|[a-z]+", re.I)


def _first_color(value: str) -> Color | None:
    for token in _COLOR_TOKEN.findall(value):
        color = parse_color(token)
        if color is not None:
            return color
    return None


def _luminance(rgb: tuple[float, float, float]) -> float:
    def channel(c: float) -> float:
        c = c / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def contrast(fg: tuple[float, float, float], bg: tuple[float, float, float]) -> float:
    a, b = _luminance(fg), _luminance(bg)
    hi, lo = max(a, b), min(a, b)
    return (hi + 0.05) / (lo + 0.05)


_LENGTH = re.compile(r"^(-?\d*\.?\d+)\s*(px|pt|em|rem|ex|ch|in|cm|mm|pc|vw|vh|%)?$")
_FONT_KEYWORDS = {
    "xx-small": 9.0, "x-small": 10.0, "small": 13.0, "medium": 16.0,
    "large": 18.0, "x-large": 24.0, "xx-large": 32.0, "xxx-large": 48.0,
}
_FONT_ATTR_SIZES = {1: 10.0, 2: 13.0, 3: 16.0, 4: 18.0, 5: 24.0, 6: 32.0, 7: 48.0}


def _px(value: str | None, font_px: float = ROOT_FONT_PX, percent_of: float | None = None) -> float | None:
    """A CSS length in pixels, or None when it cannot be known."""
    if not value:
        return None
    m = _LENGTH.match(value.strip().lower())
    if not m:
        return None
    number, unit = float(m.group(1)), m.group(2)
    if unit is None:
        return number if number == 0 else None
    if unit == "px":
        return number
    if unit == "pt":
        return number * 4 / 3
    if unit in ("em", "ex", "ch"):
        return number * font_px * (1.0 if unit == "em" else 0.5)
    if unit == "rem":
        return number * ROOT_FONT_PX
    if unit == "%":
        return None if percent_of is None else number * percent_of / 100
    if unit == "vw":
        return number * VIEWPORT_PX / 100
    if unit == "vh":
        return number * 800 / 100
    return number * {"in": 96.0, "cm": 37.8, "mm": 3.78, "pc": 16.0}[unit]


def _number(value: str | None) -> float | None:
    if not value:
        return None
    v = value.strip()
    try:
        return float(v[:-1]) / 100 if v.endswith("%") else float(v)
    except ValueError:
        return None


# Properties that can hide text or change whether it is legible. Others are ignored.
_RELEVANT = frozenset({
    "display", "visibility", "opacity", "font-size", "font", "color", "background",
    "background-color", "background-image", "height", "max-height", "width", "max-width",
    "overflow", "overflow-x", "overflow-y", "text-indent", "position", "left", "top", "right",
    "bottom", "clip", "clip-path", "transform", "filter", "mso-hide", "-webkit-text-fill-color",
})

Decls = dict[str, tuple[str, bool]]   # property -> (value, important)


def parse_declarations(text: str) -> Decls:
    out: Decls = {}
    for chunk in text[:MAX_STYLE_ATTR_CHARS].split(";"):
        if ":" not in chunk:
            continue
        prop, value = chunk.split(":", 1)
        prop = prop.strip().lower()
        if prop not in _RELEVANT:
            continue
        value = value.strip().lower()[:MAX_CSS_VALUE_CHARS]
        important = False
        if value.endswith("!important"):
            important = True
            value = value[: -len("!important")].strip()
        elif "!" in value and value.replace(" ", "").endswith("!important"):
            important = True
            value = value[: value.rindex("!")].strip()
        out[prop] = (value, important)
    return out


# --------------------------------------------------------------------------- style sheets

Compound = tuple[str | None, str | None, frozenset[str]]   # (tag, id, classes)

# Declarations that only matter through colour. They are dropped from rules whose selector
# could not be matched exactly, because over-applying them would remove legitimate text.
_COLOR_PROPS = frozenset({"color", "background", "background-color", "background-image",
                          "-webkit-text-fill-color"})


@dataclass(frozen=True)
class _Rule:
    order: int
    target: Compound
    ancestors: tuple[Compound, ...]     # outermost first
    decls: tuple[tuple[str, tuple[str, bool]], ...]


def _compound_matches(compound: Compound, tag: str, el_id: str | None, classes: frozenset[str]) -> bool:
    want_tag, want_id, want_classes = compound
    if want_tag and want_tag != tag:
        return False
    if want_id and want_id != el_id:
        return False
    return want_classes <= classes


def _parse_selector(selector: str) -> tuple[list[Compound], bool] | None:
    """Split a selector into compounds. The flag says whether parts of it had to be ignored."""
    if _DYNAMIC_PSEUDO.search(selector):
        return None
    stripped = _PSEUDO_OR_ATTR.sub("", selector)
    imprecise = stripped != selector
    if "+" in stripped or "~" in stripped:
        imprecise = True
        stripped = re.split(r"[+~]", stripped)[-1]
    compounds: list[Compound] = []
    for piece in re.split(r"[\s>]+", stripped.strip()):
        if not piece:
            continue
        m = _COMPOUND.match(piece)
        if not m:
            return None
        tag = (m.group(1) or "").lower() or None
        if tag == "*":
            tag = None
        el_id, classes = None, set()
        for token in re.findall(r"[.#][-\w]+", m.group(2) or ""):
            if token[0] == "#":
                el_id = token[1:]
            else:
                classes.add(token[1:])
        compounds.append((tag, el_id, frozenset(classes)))
    if not compounds:
        return None
    return compounds, imprecise


_ASCII_LOWER = {code: code + 32 for code in range(ord("A"), ord("Z") + 1)}


def _strip_css_comments(css: str) -> str:
    """Remove /* ... */ in one pass. An unclosed comment swallows the rest, as in a browser."""
    out = []
    pos = 0
    while True:
        start = css.find("/*", pos)
        if start == -1:
            out.append(css[pos:])
            break
        out.append(css[pos:start])
        end = css.find("*/", start + 2)
        if end == -1:
            break
        pos = end + 2
    # "<!--" and "-->" are ignored by CSS parsers; old pages wrap style sheets in them.
    return "".join(out).replace("<!--", " ").replace("-->", " ")


def extract_style_blocks(source: str) -> list[str]:
    """The contents of every <style> element, found in a single forward scan."""
    lowered = source.translate(_ASCII_LOWER)     # same length as source, so offsets line up
    blocks: list[str] = []
    total = 0
    pos = 0
    while total < MAX_CSS_CHARS:
        start = lowered.find("<style", pos)
        if start == -1:
            break
        after = lowered[start + 6:start + 7]
        if after and after not in " \t\n\r\f/>":
            pos = start + 6                      # some other tag, such as <styles>
            continue
        opened = lowered.find(">", start)
        if opened == -1:
            break
        closed = lowered.find("</style", opened)
        content = source[opened + 1:closed if closed != -1 else len(source)]
        content = content[:MAX_CSS_CHARS - total]
        blocks.append(content)
        total += len(content)
        if closed == -1:
            break
        pos = closed + 7
    return blocks


_COMPOUND = re.compile(r"^([a-z][a-z0-9]*|\*)?((?:[.#][-\w]+)*)$", re.I)
_DYNAMIC_PSEUDO = re.compile(
    r":{1,2}(hover|active|focus|focus-within|focus-visible|visited|target|before|after|"
    r"first-line|first-letter|placeholder|selection|checked|disabled)\b", re.I)
_PSEUDO_OR_ATTR = re.compile(r"\[[^\]]*\]|:{1,2}[-\w]+(\([^)]*\))?")


def _media_matches(query: str) -> bool:
    """Would this media query apply on a 1200px-wide, light-mode screen?"""
    for alternative in query.lower().split(","):
        alternative = alternative.strip()
        negate = False
        if alternative.startswith("not "):
            negate, alternative = True, alternative[4:]
        if alternative.startswith("only "):
            alternative = alternative[5:]
        ok = True
        for term in re.split(r"\band\b", alternative):
            term = term.strip()
            if not term or term in ("all", "screen"):
                continue
            if term in ("print", "speech", "tty", "tv", "projection", "handheld", "braille", "embossed", "aural"):
                ok = False
                break
            m = re.match(r"^\(\s*([-\w]+)\s*(?::\s*([^)]+))?\)$", term)
            if not m:
                continue
            feature, value = m.group(1), (m.group(2) or "").strip()
            width = _px(value)
            if feature in ("max-width", "max-device-width") and width is not None:
                ok = VIEWPORT_PX <= width
            elif feature in ("min-width", "min-device-width") and width is not None:
                ok = VIEWPORT_PX >= width
            elif feature == "prefers-color-scheme":
                ok = value != "dark"
            elif feature == "orientation":
                ok = value != "portrait"
            if not ok:
                break
        if ok != negate:
            return True
    return False


def parse_stylesheet(css: str, _order: list[int] | None = None, _depth: int = 0) -> list[_Rule]:
    order = _order if _order is not None else [0]
    if _depth == 0:
        css = _strip_css_comments(css)
    rules: list[_Rule] = []
    pos, length = 0, len(css)
    while pos < length and order[0] < MAX_CSS_RULES:
        brace = css.find("{", pos)
        if brace == -1:
            break
        prelude = css[pos:brace].strip()
        # A stray ';' before the block (for example after @import) ends an earlier statement.
        if ";" in prelude:
            prelude = prelude.rsplit(";", 1)[1].strip()
        depth, end = 1, brace + 1
        while end < length and depth:
            if css[end] == "{":
                depth += 1
            elif css[end] == "}":
                depth -= 1
            end += 1
        body = css[brace + 1:end - 1] if depth == 0 else css[brace + 1:end]
        pos = end
        if prelude.startswith("@"):
            name = prelude.split(None, 1)[0].lower()
            if _depth < 4 and (
                (name == "@media" and _media_matches(prelude[len("@media"):]))
                or name in ("@supports", "@layer", "@document", "@container")
            ):
                rules.extend(parse_stylesheet(body, order, _depth + 1))
            continue
        decls = parse_declarations(body)
        if not decls:
            continue
        for selector in prelude.split(","):
            parsed = _parse_selector(selector.strip())
            if parsed is None:
                continue
            compounds, imprecise = parsed
            # A selector that could only be matched loosely is over-applied for the properties
            # that hide outright, and ignored for colour.
            kept = {p: v for p, v in decls.items() if not (imprecise and p in _COLOR_PROPS)}
            if not kept:
                continue
            order[0] += 1
            rules.append(_Rule(order[0], compounds[-1], tuple(compounds[:-1]), tuple(kept.items())))
    return rules


class _Sheet:
    def __init__(self, rules: list[_Rule]):
        self.by_class: dict[str, list[_Rule]] = {}
        self.by_id: dict[str, list[_Rule]] = {}
        self.by_tag: dict[str, list[_Rule]] = {}
        self.universal: list[_Rule] = []
        for rule in rules:
            tag, el_id, classes = rule.target
            if classes:
                self.by_class.setdefault(next(iter(classes)), []).append(rule)
            elif el_id:
                self.by_id.setdefault(el_id, []).append(rule)
            elif tag:
                self.by_tag.setdefault(tag, []).append(rule)
            else:
                self.universal.append(rule)
        self.empty = not rules

    def declarations(self, tag: str, el_id: str | None, classes: frozenset[str],
                     ancestors: list["_Frame"]) -> Decls:
        """Merged declarations for an element. ``ancestors`` is its open-element stack."""
        if self.empty:
            return {}
        candidates: dict[int, _Rule] = {}
        for rule in self.universal:
            candidates[rule.order] = rule
        for rule in self.by_tag.get(tag, ()):
            candidates[rule.order] = rule
        if el_id:
            for rule in self.by_id.get(el_id, ()):
                candidates[rule.order] = rule
        for cls in classes:
            for rule in self.by_class.get(cls, ()):
                candidates[rule.order] = rule
        merged: Decls = {}
        for order in sorted(candidates):
            rule = candidates[order]
            if not _compound_matches(rule.target, tag, el_id, classes):
                continue
            if rule.ancestors and not self._ancestors_match(rule.ancestors, ancestors):
                continue
            for prop, (value, important) in rule.decls:
                if prop in merged and merged[prop][1] and not important:
                    continue
                merged[prop] = (value, important)
        return merged

    @staticmethod
    def _ancestors_match(wanted: tuple[Compound, ...], stack: list["_Frame"]) -> bool:
        index = len(stack) - 1
        for compound in reversed(wanted):
            while index >= 0 and not _compound_matches(
                compound, stack[index].tag, stack[index].el_id, stack[index].classes
            ):
                index -= 1
            if index < 0:
                return False
            index -= 1
        return True


# --------------------------------------------------------------------------- HTML walk

_VOID = frozenset({
    "area", "base", "basefont", "bgsound", "br", "col", "embed", "frame", "hr", "img", "input",
    "keygen", "link", "meta", "param", "source", "track", "wbr",
})
# Never rendered as text by a mail client. Their content is dropped without being counted
# as "hidden", so the report only reflects deliberate hiding.
_DROP = frozenset({
    "script", "style", "title", "template", "noscript", "object", "iframe", "svg", "math",
    "canvas", "audio", "video", "select", "textarea", "datalist", "map", "noframes", "applet",
    "frameset", "noembed", "xml",
})
_HEAD_CONTENT = frozenset({"meta", "link", "title", "style", "script", "base", "noscript", "template",
                           "basefont", "bgsound"})
_BLOCK = frozenset({
    "address", "article", "aside", "blockquote", "center", "dd", "details", "dialog", "div", "dl",
    "dt", "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6",
    "header", "hgroup", "li", "main", "nav", "ol", "p", "pre", "section", "summary", "table",
    "tbody", "tfoot", "thead", "tr", "ul", "caption",
})
_CLOSES_P = _BLOCK | {"hr"}
_TABLE_PARTS = frozenset({"table", "tbody", "thead", "tfoot", "tr", "td", "th", "caption", "colgroup"})
_SCOPE_WALLS = frozenset({"td", "th", "caption", "table"})
_LINK_SCHEMES = ("http://", "https://", "mailto:", "tel:")


class _Frame:
    __slots__ = ("tag", "el_id", "classes", "dropped", "hidden", "visible", "font_px", "color",
                 "bg", "href", "link_mark", "pre", "counted")

    def __init__(self, tag: str):
        self.tag = tag
        self.el_id: str | None = None
        self.classes: frozenset[str] = frozenset()
        self.dropped = False         # inside an element whose content is never shown as text
        self.hidden = False          # structurally hidden: applies to every descendant
        self.visible = True          # CSS visibility, which a descendant may switch back on
        self.font_px = ROOT_FONT_PX
        self.color: Color = (0.0, 0.0, 0.0, 1.0)
        self.bg: tuple[float, float, float] | None = (255.0, 255.0, 255.0)   # None = unknown
        self.href: str | None = None
        self.link_mark = 0
        self.pre = False
        self.counted = False


def _structurally_hidden(style: dict[str, str], font_px: float) -> bool:
    get = style.get
    display = get("display")
    if display and display.split()[0] == "none":
        return True
    opacity = _number(get("opacity"))
    if opacity is not None and opacity <= MIN_ALPHA:
        return True
    if get("mso-hide") == "all":
        return True
    overflow = " ".join(filter(None, (get("overflow"), get("overflow-x"), get("overflow-y"))))
    if "hidden" in overflow or "clip" in overflow:
        for prop in ("height", "max-height", "width", "max-width"):
            size = _px(get(prop), font_px)
            if size is not None and size <= 1:
                return True
    indent = _px(get("text-indent"), font_px)
    if indent is not None and indent <= -100:
        return True
    if get("position") in ("absolute", "fixed"):
        for prop in ("left", "top", "right", "bottom"):
            offset = _px(get(prop), font_px)
            if offset is not None and offset <= -100:
                return True
    clip = get("clip")
    if clip and re.match(r"rect\(\s*(?:0|1)(?:px)?(?:[\s,]+(?:0|1)(?:px)?){3}\s*\)", clip):
        return True
    clip_path = get("clip-path")
    if clip_path and re.search(r"inset\(\s*(?:50|100)%|circle\(\s*0", clip_path):
        return True
    transform = get("transform")
    if transform and re.search(r"scale[xy]?\(\s*0(?:\.0+)?\s*[,)]", transform):
        return True
    css_filter = get("filter")
    if css_filter and re.search(r"opacity\(\s*0(?:\.0+)?%?\s*\)", css_filter):
        return True
    return False


def _font_size(style: dict[str, str], attrs: dict[str, str], tag: str, parent_px: float) -> float:
    value = style.get("font-size")
    if value is None and "font" in style:
        m = re.search(r"(?<![\w.#-])(\d*\.?\d+)(px|pt|em|rem|%)", style["font"])
        if m:
            value = m.group(1) + m.group(2)
        elif re.match(r"^\s*0(\s|/|$)", style["font"]):
            value = "0"
    if value is not None:
        value = value.strip()
        if value in _FONT_KEYWORDS:
            return _FONT_KEYWORDS[value]
        if value == "smaller":
            return parent_px * 0.83
        if value == "larger":
            return parent_px * 1.2
        size = _px(value, parent_px, percent_of=parent_px)
        if size is not None:
            return max(0.0, size)
    if tag == "font" and attrs.get("size"):
        raw = attrs["size"].strip()
        try:
            step = 3 + int(raw) if raw[:1] in "+-" else int(raw)
            return _FONT_ATTR_SIZES[max(1, min(7, step))]
        except ValueError:
            pass
    return parent_px


class _TooSlow(Exception):
    pass


class _Renderer(HTMLParser):
    def __init__(self, sheet: _Sheet):
        super().__init__(convert_charrefs=True)
        self.sheet = sheet
        self.report = Report()
        self.out: list[str] = []
        self.stack: list[_Frame] = [_Frame("#root")]
        # Where each open element sits in the stack, so that finding "the nearest open <p>"
        # never means walking the stack. Deeply nested markup stays linear to process.
        self._where: dict[str, list[int]] = {}
        self._drops: list[int] = []
        self._deadline = time.monotonic() + RENDER_SECONDS
        self._ticks = 0

    def _tick(self) -> None:
        """Called on every parser event; gives up when a message takes unreasonably long."""
        self._ticks += 1
        if self._ticks % 128 == 0 and time.monotonic() > self._deadline:
            raise _TooSlow()

    # ---- output buffer ----

    def _tail(self) -> str:
        return self.out[-1][-1:] if self.out else ""

    def _emit(self, text: str) -> None:
        if not text:
            return
        if text[0] == " " and self._tail() in ("", " ", "\n", QUOTE_OPEN, QUOTE_CLOSE):
            text = text.lstrip(" ")
        if text:
            self.out.append(text)

    def _break(self) -> None:
        if self.out and self._tail() not in ("\n", QUOTE_OPEN, QUOTE_CLOSE):
            self.out.append("\n")

    # ---- element state ----

    def _style_for(self, frame: _Frame, attrs: dict[str, str]) -> dict[str, str]:
        merged = self.sheet.declarations(frame.tag, frame.el_id, frame.classes, self.stack)
        inline = parse_declarations(attrs["style"]) if attrs.get("style") else {}
        for prop, (value, important) in inline.items():
            if prop in merged and merged[prop][1] and not important:
                continue
            merged[prop] = (value, important)
        return {prop: value for prop, (value, _) in merged.items()}

    def _legible(self, frame: _Frame) -> bool:
        if frame.hidden or not frame.visible or frame.font_px < MIN_FONT_PX:
            return False
        r, g, b, alpha = frame.color
        if alpha <= MIN_ALPHA:
            return False
        if frame.bg is None:
            return True
        if alpha < 1.0:
            r, g, b = (alpha * c + (1 - alpha) * k for c, k in zip((r, g, b), frame.bg))
        return contrast((r, g, b), frame.bg) >= MIN_CONTRAST

    def _open(self, tag: str, attrs: dict[str, str]) -> _Frame:
        parent = self.stack[-1]
        frame = _Frame(tag)
        frame.el_id = attrs.get("id") or None
        frame.classes = frozenset(attrs.get("class", "").split())
        frame.dropped = parent.dropped or tag in _DROP
        style = self._style_for(frame, attrs)
        frame.font_px = _font_size(style, attrs, tag, parent.font_px)
        frame.pre = parent.pre or tag == "pre"

        frame.visible = parent.visible
        visibility = style.get("visibility")
        if visibility in ("hidden", "collapse"):
            frame.visible = False
        elif visibility == "visible":
            frame.visible = True

        color = parse_color(style.get("-webkit-text-fill-color")) or parse_color(style.get("color"))
        if color is None and tag == "font":
            color = parse_color(attrs.get("color"), allow_bare_hex=True)
        if color is None and tag == "body":
            color = parse_color(attrs.get("text"), allow_bare_hex=True)
        frame.color = color if color is not None else parent.color

        background = style.get("background", "")
        image = style.get("background-image", "")
        has_image = (
            "url(" in background or "gradient" in background
            or (image not in ("", "none"))
            or bool(attrs.get("background"))
        )
        own_bg = parse_color(style.get("background-color"))
        if own_bg is None and background:
            own_bg = _first_color(background)
        if own_bg is None:
            own_bg = parse_color(attrs.get("bgcolor"), allow_bare_hex=True)
        if has_image:
            frame.bg = None
        elif own_bg is not None and own_bg[3] > 0.5:
            frame.bg = own_bg[:3]
        else:
            frame.bg = parent.bg

        frame.hidden = (
            parent.hidden
            or frame.dropped
            or "hidden" in attrs
            or _structurally_hidden(style, frame.font_px)
        )
        # Count each place where hiding starts, not every element underneath it.
        if not frame.dropped and self._legible(parent) and not self._legible(frame):
            frame.counted = True
            self.report.hidden_elements += 1
        return frame

    # ---- implied end tags ----

    def _push(self, frame: _Frame) -> None:
        index = len(self.stack)
        self.stack.append(frame)
        self._where.setdefault(frame.tag, []).append(index)
        if frame.tag in _DROP:
            self._drops.append(index)

    def _nearest(self, tags) -> int:
        """Stack index of the innermost open element with one of these tags; 0 if there is none."""
        best = 0
        for tag in tags:
            found = self._where.get(tag)
            if found and found[-1] > best:
                best = found[-1]
        return best

    def _nearest_drop(self) -> int:
        return self._drops[-1] if self._drops else 0

    def _close_open(self, tags, walls) -> None:
        """Close the innermost open element in ``tags`` unless a wall stands between it and here."""
        target = self._nearest(tags)
        if target and target >= max(self._nearest(walls), self._nearest_drop()):
            self._pop_to(target)

    def _pop_to(self, index: int) -> None:
        while len(self.stack) > index:
            frame = self.stack.pop()
            self._where[frame.tag].pop()
            if frame.tag in _DROP:
                self._drops.pop()
            self._close(frame)

    def _close(self, frame: _Frame) -> None:
        tag = frame.tag
        if tag == "a" and frame.href and self._legible(frame):
            text = "".join(self.out[frame.link_mark:]).strip()
            href = frame.href
            bare = href.split(":", 1)[1] if href.startswith(("mailto:", "tel:")) else href
            if text and text.rstrip("/") not in (href.rstrip("/"), bare.rstrip("/")):
                shown = href if len(href) <= MAX_LINK_CHARS else href[: MAX_LINK_CHARS - 1] + "…"
                self.out.append(f" ({shown})")
        if tag == "blockquote" and not frame.hidden:
            self._break()
            self.out.append(QUOTE_CLOSE)
            self.out.append("\n")
        elif tag in _BLOCK and not frame.hidden:
            self._break()
            if tag in ("p", "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul", "ol", "pre"):
                self.out.append("\n")   # blank line after a paragraph-like block

    # ---- HTMLParser callbacks ----

    def handle_startendtag(self, tag, attrs):
        # HTML ignores "/>" on non-void elements: <div hidden/> opens a div.
        self.handle_starttag(tag, attrs)

    def handle_starttag(self, tag, attrs):
        self._tick()
        tag = tag.lower()
        attr_map = {name.lower(): (value or "") for name, value in attrs}
        top = self.stack[-1]

        if top.tag == "head" and tag not in _HEAD_CONTENT:
            self._close_open({"head"}, set())   # browsers end <head> at the first body content
        if tag == "html" and len(self.stack) > 1:
            return

        if tag in _VOID:
            parent = self.stack[-1]
            if tag in _CLOSES_P:
                self._close_open({"p"}, _SCOPE_WALLS)
                parent = self.stack[-1]
            if parent.hidden:
                return
            if tag == "br":
                self.out.append("\n")
            elif tag == "hr":
                self._break()
                self.out.append("---\n")
            elif tag == "img":
                self.report.images += 1
            return

        if tag in _CLOSES_P:
            self._close_open({"p"}, _SCOPE_WALLS)
        if tag == "li":
            self._close_open({"li"}, {"ul", "ol"} | _SCOPE_WALLS)
        elif tag in ("dd", "dt"):
            self._close_open({"dd", "dt"}, {"dl"} | _SCOPE_WALLS)
        elif tag in ("td", "th"):
            self._close_open({"td", "th"}, {"tr", "table"})
        elif tag == "tr":
            self._close_open({"tr"}, {"table"})
        elif tag in ("tbody", "thead", "tfoot"):
            self._close_open({"tbody", "thead", "tfoot"}, {"table"})
        elif tag == "option":
            self._close_open({"option"}, {"select"})

        frame = self._open(tag, attr_map)
        self._push(frame)
        if frame.hidden:
            return
        if tag == "blockquote":
            self._break()
            self.out.append(QUOTE_OPEN)
        elif tag in _BLOCK:
            self._break()
            if tag == "li":
                self.out.append("- ")
        elif tag in ("td", "th"):
            if self._tail() not in ("", " ", "\n"):
                self.out.append(" ")
        elif tag == "a":
            href, _ = clean_text(attr_map.get("href", "").strip())
            if href.lower().startswith(_LINK_SCHEMES):
                frame.href = href
                frame.link_mark = len(self.out)

    def handle_endtag(self, tag):
        self._tick()
        tag = tag.lower()
        if tag in _VOID or tag in ("html", "body"):
            return   # content after </body> is still rendered by browsers
        found = self._where.get(tag)
        if not found:
            return
        target = found[-1]
        # An end tag cannot reach out of a table cell, a table, or a never-rendered element.
        # Table-part end tags may leave a cell but not the table they are in.
        walls = ("table",) if tag in _TABLE_PARTS else _SCOPE_WALLS
        if target >= max(self._nearest(walls), self._nearest_drop()):
            self._pop_to(target)

    def handle_data(self, data):
        self._tick()
        frame = self.stack[-1]
        if frame.dropped:
            return
        if frame.tag == "head":
            if not data.strip():
                return
            self._close_open({"head"}, set())
            frame = self.stack[-1]
        text, removed = clean_text(data)
        self.report.invisible_chars += removed
        if not self._legible(frame):
            self.report.hidden_chars += len(text.strip())
            return
        if frame.pre:
            self.out.append(text)
        else:
            self._emit(re.sub(r"\s+", " ", text))

    def finish(self) -> str:
        self.close()
        self._pop_to(1)
        return _finalise("".join(self.out))


def _finalise(text: str) -> str:
    lines: list[str] = []
    depth = 0
    for raw in text.split("\n"):
        while raw[:1] in (QUOTE_OPEN, QUOTE_CLOSE):
            depth = depth + 1 if raw[0] == QUOTE_OPEN else max(0, depth - 1)
            raw = raw[1:]
        raw = raw.replace(QUOTE_OPEN, "").replace(QUOTE_CLOSE, "")
        line = raw.rstrip()
        if depth and line:
            line = "> " * depth + line.lstrip()
        lines.append(line)
    joined = "\n".join(lines)
    joined = re.sub(r"\n{3,}", "\n\n", joined)
    return joined.strip()


def html_to_text(source: str) -> tuple[str, Report]:
    """Render HTML to the text a reader would see. Never raises.

    The source is parsed as it arrived. Invisible characters are removed from text nodes
    afterwards, not from the markup, so the parser sees the same tags a browser would.
    """
    rules: list[_Rule] = []
    order = [0]
    for block in extract_style_blocks(source):
        rules.extend(parse_stylesheet(block, order))
    renderer = _Renderer(_Sheet(rules))
    try:
        renderer.feed(source)
        text = renderer.finish()
    except _TooSlow:
        return WITHHELD_SLOW, renderer.report
    except Exception:
        return WITHHELD_BROKEN, renderer.report
    return text, renderer.report


WITHHELD_SLOW = "[This message's HTML took too long to process safely, so its body is withheld.]"
WITHHELD_BROKEN = "[This message's HTML could not be parsed safely, so its body is withheld.]"


def plain_to_text(source: str) -> tuple[str, Report]:
    text, removed = clean_text(source)
    report = Report(invisible_chars=removed)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{4,}", "\n\n\n", text)
    return text.strip(), report


# --------------------------------------------------------------------------- quoted replies

_WROTE = re.compile(r"^(on .{4,200} wrote:|.{1,120}\bwrote:)$", re.I)
_ORIGINAL = re.compile(r"^-{2,}\s*(original message|forwarded message)\s*-{2,}$", re.I)
_OUTLOOK_FROM = re.compile(r"^(from|von|de):\s+\S", re.I)
_OUTLOOK_NEXT = re.compile(r"^(sent|date|to|subject|gesendet|datum|an|betreff):\s", re.I)
OMITTED = "[earlier messages quoted here were omitted]"


def strip_quoted(text: str) -> str:
    """Drop quoted earlier messages from a reply, for thread views where they repeat."""
    lines = text.split("\n")
    out: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if stripped.startswith(">"):
            while out and (not out[-1].strip() or _WROTE.match(out[-1].strip())):
                out.pop()
            while index < len(lines) and (lines[index].strip().startswith(">") or not lines[index].strip()):
                index += 1
            out.append(OMITTED)
            continue
        outlook = _OUTLOOK_FROM.match(stripped) and any(
            _OUTLOOK_NEXT.match(l.strip()) for l in lines[index + 1:index + 5]
        )
        if _ORIGINAL.match(stripped) or outlook:
            while out and not out[-1].strip():
                out.pop()
            out.append(OMITTED)
            break
        out.append(line)
        index += 1
    return "\n".join(out).strip()
