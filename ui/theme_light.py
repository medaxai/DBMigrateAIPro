"""
Light theme — white surfaces, blue primary, green for success.

The UI was written dark-first: ``ui/theme.py`` holds dark tokens, and ~1,800
colour literals across the panels repeat them. Rather than edit every panel,
the light theme is a *transform* applied where colours reach Qt:

  * ``QWidget.setStyleSheet`` / ``QApplication.setStyleSheet`` — every hex,
    ``rgb()`` and ``rgba()`` in a stylesheet is rewritten;
  * ``QColor(...)`` built from a string or RGB ints — the same rewrite, so
    painted widgets (canvas, nodes, HUD) follow.

One rule set means every panel changes consistently:

  * the design tokens map to curated values (:data:`CURATED`);
  * any other neutral colour flips lightness: dark backgrounds become white
    and light greys, light text becomes slate, keeping its order;
  * any other saturated colour keeps its *role* but joins the light
    palette's family: orange (the old brand), cyan and violet fold into
    blue; green stays green; red and amber stay as danger and warning.
    Dark tints become soft pastel backgrounds; bright accents become
    readable mid-tones on white.

Pure white is left alone: in this codebase it is the text on accent
buttons, which stay saturated.

``DBMIGRATE_THEME=dark`` skips :func:`install` and restores the dark UI.
"""

from __future__ import annotations

import colorsys
import re
from functools import lru_cache
from typing import Tuple

#: Dark token → light value. Everything here is a deliberate design choice;
#: the algorithmic rule covers the rest.
CURATED = {
    # surfaces
    "#0a0e17": "#f3f6fb",   # window
    "#0b0f1a": "#ffffff",   # base surface / header
    "#111827": "#ffffff",   # cards / panels
    "#1a2336": "#eef3fb",   # hover / popups
    "#0c1220": "#ffffff",   # inputs
    "#11182a": "#f7f9fd",   # input hover
    # lines
    "#222c42": "#e2e8f0",
    "#2a3550": "#cbd5e1",
    # text
    "#e5ebf5": "#0f172a",
    "#c2cadb": "#334155",
    "#67718d": "#64748b",
    "#3d4660": "#94a3b8",
    # brand (was orange) → blue
    "#f97316": "#2563eb",
    "#fb8540": "#3b82f6",
    "#ea5a0c": "#1d4ed8",
    # secondary + semantic
    "#22d3ee": "#0284c7",
    "#3da9fc": "#2563eb",
    "#2dd4a7": "#16a34a",
    "#ff5570": "#dc2626",
    "#ffb547": "#d97706",
    "#a78bfa": "#4f46e5",
}

#: Hue families of the light palette: (target hue°, saturation, lightness
#: for a foreground accent on white).
_FAMILIES = {
    "blue":   (221, 0.83, 0.53),
    "sky":    (200, 0.90, 0.40),
    "indigo": (239, 0.72, 0.55),
    "green":  (142, 0.72, 0.36),
    "orange": (24, 0.90, 0.48),
    "amber":  (38, 0.92, 0.42),
    "red":    (0, 0.72, 0.50),
}


def _family(h: float) -> str:
    # The old brand orange itself is in CURATED and becomes blue; any other
    # orange is semantic ("High" severity, warnings) and stays warm.
    deg = h * 360
    if deg < 12 or deg >= 335:
        return "red"
    if deg < 36:
        return "orange"
    if deg < 68:
        return "amber"
    if deg < 168:
        return "green"
    if deg < 200:
        return "sky"
    if deg < 252:
        return "blue"
    return "indigo"


def _neutral_lightness(l: float) -> float:
    """Flip a dark-theme grey into the light ramp, preserving order within
    each band: backgrounds → near-white, borders → light grey, dim text →
    mid grey, bright text → slate."""
    if l <= 0.22:
        return 1.0 - l * 0.42          # 0.00→1.00 … 0.22→0.91
    if l <= 0.5:
        return 0.80 - (l - 0.22) * 1.15  # 0.22→0.80 … 0.50→0.48
    return 0.48 - (l - 0.5) * 0.76     # 0.50→0.48 … 1.00→0.10


#: Colours passed through untouched — vendor brand colours (the database
#: node headers) that people recognise and that already read on white.
_KEEP: set = set()


def keep(*hex_colours: str) -> None:
    """Exempt these colours from the transform."""
    for h in hex_colours:
        _KEEP.add(h.lower())
    light_rgb.cache_clear()
    remap_css.cache_clear()


@lru_cache(maxsize=4096)
def light_rgb(r: int, g: int, b: int) -> Tuple[int, int, int]:
    """The light-theme counterpart of one dark-theme colour."""
    if (r, g, b) == (255, 255, 255) or f"#{r:02x}{g:02x}{b:02x}" in _KEEP:
        return r, g, b
    hexed = f"#{r:02x}{g:02x}{b:02x}"
    if hexed in CURATED:
        c = CURATED[hexed]
        return int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16)
    h, l, s = colorsys.rgb_to_hls(r / 255, g / 255, b / 255)
    # Neutral by chroma, not HLS saturation: HLS inflates saturation for
    # dark colours, so the dark theme's navy greys (#1e2535: s≈0.28,
    # chroma 0.09) read as "coloured" and lost their role as borders.
    chroma = (max(r, g, b) - min(r, g, b)) / 255
    # A light, washed-out colour (#93a4c3) was secondary *text* on the dark
    # background, not an accent: promoting it to blue turned every label
    # and table header blue. Real accents are saturated (#3da9fc: s 0.97).
    # 0.20: the muted label grey #6b7591 has chroma 0.149; the accents in
    # this codebase are all above 0.5.
    if chroma < 0.20 or (l > 0.55 and s < 0.5):
        nl = _neutral_lightness(l)
        nh, ns = (h, min(s, 0.22)) if chroma > 0.01 else (215 / 360, 0.16)
    else:
        th, ts, tl = _FAMILIES[_family(h)]
        nh = th / 360
        if l < 0.16:            # dark tint behind a badge → soft pastel
            ns, nl = min(ts, 0.70), 0.95
        elif l < 0.24:          # tinted border
            ns, nl = min(ts, 0.55), 0.84
        else:                   # accent or filled button: stays solid, and a
            ns = ts             # darker original stays a little darker, so
            nl = tl - (0.07 if l < 0.42 else 0.0)  # gradients keep depth
    nr, ng, nb = colorsys.hls_to_rgb(nh, max(0.0, min(1.0, nl)), ns)
    return round(nr * 255), round(ng * 255), round(nb * 255)


_HEX = re.compile(r"#([0-9a-fA-F]{8}|[0-9a-fA-F]{6}|[0-9a-fA-F]{3})\b")
_RGB = re.compile(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*(,\s*[\d.]+\s*)?\)")


def light_hex(value: str) -> str:
    """For ``QColor(str)``. An 8-digit literal is written ``#RRGGBBAA`` in
    this codebase (``f"{colour}22"`` = the colour at 13 %) but QColor reads
    ``#AARRGGBB``, so it is returned in QColor's order."""
    m = _HEX.fullmatch(value.strip())
    if not m:
        return value
    v = _expand(m.group(1))
    r, g, b = light_rgb(int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16))
    alpha = v[6:] if len(v) == 8 else ""
    return f"#{alpha}{r:02x}{g:02x}{b:02x}"


def _expand(v: str) -> str:
    return "".join(ch * 2 for ch in v) if len(v) == 3 else v


def _hex_sub(m: re.Match) -> str:
    """For stylesheets. 8-digit literals become ``rgba()``: the code means
    ``#RRGGBBAA`` (a soft tint of the colour) while Qt's parser reads
    ``#AARRGGBB`` — which is why tinted badges and severity cards rendered
    as unrelated dark olive and maroon blocks even in the dark theme."""
    v = _expand(m.group(1))
    r, g, b = light_rgb(int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16))
    if len(v) == 8:
        return f"rgba({r},{g},{b},{int(v[6:8], 16)})"
    return f"#{r:02x}{g:02x}{b:02x}"


def _rgb_sub(m: re.Match) -> str:
    r, g, b = light_rgb(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    if m.group(4):
        return f"rgba({r},{g},{b}{m.group(4)})"
    return f"rgb({r},{g},{b})"


_WHITE_TEXT = re.compile(r"(?<![-\w])color\s*:\s*(#fff\b|#ffffff\b|white\b)", re.I)
_BG_COLOUR = re.compile(r"background(?:-color)?\s*:[^;{}]*?"
                        r"(#[0-9a-fA-F]{6}\b|rgba?\(\s*\d+\s*,\s*\d+\s*,\s*\d+"
                        r"(?:\s*,\s*([\d.]+))?)")
_DECLS = re.compile(r"\{([^{}]*)\}")


def _parse_rgb(token: str) -> Tuple[int, int, int]:
    if token.startswith("#"):
        return int(token[1:3], 16), int(token[3:5], 16), int(token[5:7], 16)
    r, g, b = (int(x) for x in re.findall(r"\d+", token)[:3])
    return r, g, b


def _fix_white_text(decls: str) -> str:
    """White text stays white on accent fills, but the dark theme also put
    white text on dark *tints* — an active tab, a step badge — and those
    tints become pastels: white on pastel vanished. In such a block the
    text takes the background's accent colour (slate if it is neutral)."""
    if not _WHITE_TEXT.search(decls):
        return decls
    m = _BG_COLOUR.search(decls)
    if not m:
        # White on an explicitly transparent background was the dark theme's
        # "brightest text" (an active nav label, the current step); on white
        # it must be the darkest. With no background at all it may sit on a
        # coloured parent, so it is left alone.
        if re.search(r"background(?:-color)?\s*:\s*transparent", decls):
            return _WHITE_TEXT.sub("color:#0f172a", decls)
        return decls
    # Runs on already-mapped colours (see remap_css), so what it writes is
    # final and never transformed a second time.
    r, g, b = _parse_rgb(m.group(1))
    h, l, _s = colorsys.rgb_to_hls(r / 255, g / 255, b / 255)
    if m.group(2):
        # A translucent tint is seen over a light page: what matters is the
        # blend, not the colour (a 13 % blue reads as near-white).
        a = float(m.group(2))
        a = a / 255 if a > 1 else a
        l = l * a + 0.97 * (1 - a)
    if l < 0.8:
        return decls                            # still a solid fill
    if (max(r, g, b) - min(r, g, b)) / 255 < 0.06:
        text = "#0f172a"
    else:
        th, ts, tl = _FAMILIES[_family(h)]
        tr, tg, tb = colorsys.hls_to_rgb(th / 360, tl - 0.08, ts)
        text = f"#{round(tr * 255):02x}{round(tg * 255):02x}{round(tb * 255):02x}"
    return _WHITE_TEXT.sub(f"color:{text}", decls)


def _remap_raw(css: str) -> str:
    """Convert dark-theme colours in *css* (no idempotency handling)."""
    if not css:
        return css
    css = _RGB.sub(_rgb_sub, _HEX.sub(_hex_sub, css))
    # Contrast pass on the mapped result (white stays white through mapping).
    if "{" in css:
        return _DECLS.sub(lambda m: "{" + _fix_white_text(m.group(1)) + "}", css)
    return _fix_white_text(css)            # an inline "color:…; background:…"


#: Converted CSS is wrapped in these comments so it is never converted
#: twice. Code often copies a stylesheet — ``box.setStyleSheet(
#: other.styleSheet())``, or ``other.styleSheet() + "QSpinBox{…}"`` — and
#: ``styleSheet()`` returns the already-light colours: converting them again
#: flipped light back to dark (a copied group box rendered greyed out with a
#: black frame). Segments inside the markers are kept; anything outside them
#: is still converted.
_OPEN, _CLOSE = "/*lt{*/", "/*}lt*/"
_DONE = re.compile(re.escape(_OPEN) + r".*?" + re.escape(_CLOSE), re.S)


@lru_cache(maxsize=8192)
def remap_css(css: str) -> str:
    """Rewrite every colour in a stylesheet to the light theme, once."""
    if not css:
        return css
    out, pos = [], 0
    for m in _DONE.finditer(css):
        raw = css[pos:m.start()]
        if raw.strip():
            out.append(_OPEN + _remap_raw(raw) + _CLOSE)
        out.append(m.group(0))
        pos = m.end()
    tail = css[pos:]
    if tail.strip():
        out.append(_OPEN + _remap_raw(tail) + _CLOSE)
    return "".join(out)


def remap_html(text: str) -> str:
    """Rich text (``<span style='color:…'>``, ``<font color=…>``) set on a
    QLabel or a log QTextEdit never passes through a stylesheet; give it the
    same colour mapping."""
    if not text or "<" not in text or "color" not in text.lower():
        return text
    return _remap_raw(text)      # no markers: this is HTML, not a stylesheet


_installed = False


def install() -> None:
    """Route every stylesheet and QColor through the light transform. Call
    once, before any ``ui`` module is imported."""
    global _installed
    if _installed:
        return
    _installed = True
    from PyQt6 import QtGui, QtWidgets

    w_set = QtWidgets.QWidget.setStyleSheet
    a_set = QtWidgets.QApplication.setStyleSheet

    def widget_set(self, css):
        return w_set(self, remap_css(css or ""))

    def app_set(self, css):
        return a_set(self, remap_css(css or ""))

    QtWidgets.QWidget.setStyleSheet = widget_set
    QtWidgets.QApplication.setStyleSheet = app_set

    # Rich text: QLabel text (set later or passed to the constructor) and
    # the HTML that log views append.
    lbl_set = QtWidgets.QLabel.setText

    def label_set(self, text):
        return lbl_set(self, remap_html(text) if isinstance(text, str) else text)

    QtWidgets.QLabel.setText = label_set

    BaseLabel = QtWidgets.QLabel

    class LightLabel(BaseLabel):
        def __init__(self, *args, **kwargs):
            if args and isinstance(args[0], str):
                args = (remap_html(args[0]), *args[1:])
            super().__init__(*args, **kwargs)

    QtWidgets.QLabel = LightLabel

    for name in ("setHtml", "append", "insertHtml"):
        orig = getattr(QtWidgets.QTextEdit, name)

        def patched(self, text, _orig=orig):
            return _orig(self, remap_html(text) if isinstance(text, str) else text)

        setattr(QtWidgets.QTextEdit, name, patched)

    Base = QtGui.QColor

    class LightColor(Base):
        """QColor that converts dark-theme literals on construction."""

        def __init__(self, *args):
            if len(args) == 1 and isinstance(args[0], str):
                args = (light_hex(args[0]),)
            elif 3 <= len(args) <= 4 and all(isinstance(a, int) for a in args):
                args = (*light_rgb(*args[:3]), *args[3:])
            super().__init__(*args)

    QtGui.QColor = LightColor
