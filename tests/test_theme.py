"""Tests for ui/theme.py — the rebranded design tokens + stylesheet builders."""

from ui.theme import T, S, global_stylesheet


class TestThemeTokens:
    def test_accent_is_brand_orange(self):
        assert T.ACCENT == "#f97316"
        assert T.ACCENT_HI and T.ACCENT_DIM and T.ACCENT_SOFT.startswith("#f97316")

    def test_focus_uses_brand(self):
        assert T.LINE_FOCUS == T.ACCENT

    def test_secondary_and_semantic_tokens_present(self):
        assert T.CYAN and T.BLUE
        assert T.GREEN == "#2dd4a7"  # prototype ready/verified green


class TestStylesheetBuilders:
    def test_global_stylesheet_builds_and_uses_accent(self):
        css = global_stylesheet()
        assert isinstance(css, str) and len(css) > 500
        assert T.ACCENT in css  # the orange accent cascades app-wide

    def test_new_builders_exist(self):
        assert "qlineargradient" in S.button_accent()
        assert "border-radius" in S.brand_logo()
        assert ":checked" in S.nav_button()
