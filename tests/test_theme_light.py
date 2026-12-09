"""Light theme transform (ui/theme_light.py) — the rules, not the pixels."""

from __future__ import annotations

import colorsys

from ui.theme_light import CURATED, keep, light_hex, light_rgb
from ui.theme_light import remap_css as _remap_marked


def remap_css(css: str) -> str:
    """The converted text without the idempotency markers."""
    return _remap_marked(css).replace("/*lt{*/", "").replace("/*}lt*/", "")


def _l(hex_colour: str) -> float:
    h = hex_colour.lstrip("#")[-6:]
    return colorsys.rgb_to_hls(*(int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)))[1]


def test_design_tokens_use_the_curated_palette():
    for dark, light in CURATED.items():
        assert remap_css(f"color:{dark};") == f"color:{light};"


def test_neutrals_flip_but_keep_their_order():
    bg, border, muted, text = "#0b0f1a", "#232a38", "#6b7591", "#dce3f0"
    out = [_l(remap_css(c)) for c in (bg, border, muted, text)]
    assert out == sorted(out, reverse=True), "background lightest … text darkest"
    assert out[0] > 0.95 and out[-1] < 0.3


def test_accents_join_the_light_palette_by_role():
    def hue(c):
        h = remap_css(c).lstrip("#")
        return colorsys.rgb_to_hls(*(int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)))[0] * 360
    assert 210 < hue("#f97316") < 230          # old brand orange → blue
    assert 130 < hue("#2dff9f") < 155          # green stays green
    assert hue("#ff4d6d") < 12 or hue("#ff4d6d") > 345   # red stays red
    assert 15 < hue("#ff9f43") < 35            # semantic orange stays warm


def test_white_text_on_a_solid_fill_stays_white():
    assert remap_css("QPushButton{background:#f97316; color:#fff;}").endswith("color:#ffffff;}")


def test_white_text_on_a_pale_or_transparent_background_is_darkened():
    assert "color:#0f172a" in remap_css("color:#ffffff; background:transparent;")
    tinted = remap_css("QLabel{background:#f9731622; color:#ffffff;}")
    assert "color:#ffffff" not in tinted


def test_eight_digit_literals_mean_rgba_not_qts_argb():
    # The code writes f"{colour}22" for a 13 % tint; Qt would read #AARRGGBB.
    assert remap_css("background:#ff4d6d22;").startswith("background:rgba(")
    assert light_hex("#ff4d6d22").startswith("#22")       # QColor order


def test_rich_text_and_rgb_functions_are_mapped():
    out = remap_css("<span style='color:#dce3f0'>x</span> rgba(249,115,22,0.18)")
    assert "#dce3f0" not in out and "rgba(37,99,235,0.18)" in out


def test_kept_colours_pass_through():
    keep("#c0622d")
    assert light_rgb(0xC0, 0x62, 0x2D) == (0xC0, 0x62, 0x2D)


def test_converting_twice_changes_nothing():
    # box.setStyleSheet(other.styleSheet()) hands back already-light CSS.
    once = _remap_marked("QGroupBox{border:1px solid #21262d; color:#c9d1d9;}")
    assert _remap_marked(once) == once


def test_raw_css_appended_to_converted_css_is_still_converted():
    once = _remap_marked("QGroupBox{color:#c9d1d9;}")
    both = remap_css(once + "QSpinBox{background:#0d1018;}")
    assert "#0d1018" not in both and remap_css("QGroupBox{color:#c9d1d9;}") in both
