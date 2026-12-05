"""Theme resolution: built-ins, env pins, and ctx theme conversion."""

import pytest
from ctx.term import theme


class TestSelectedTheme:
    def test_default_dark(self, monkeypatch):
        monkeypatch.delenv("VX_THEME", raising=False)
        monkeypatch.delenv("COLORFGBG", raising=False)
        assert theme.selected_theme() is theme.VX_DARK

    def test_pin_light(self, monkeypatch):
        monkeypatch.setenv("VX_THEME", "light")
        assert theme.selected_theme() is theme.VX_LIGHT

    def test_pin_dark_overrides_fgbg(self, monkeypatch):
        monkeypatch.setenv("VX_THEME", "dark")
        monkeypatch.setenv("COLORFGBG", "0;15")
        assert theme.selected_theme() is theme.VX_DARK

    def test_colorfgbg_light_bg(self, monkeypatch):
        monkeypatch.delenv("VX_THEME", raising=False)
        monkeypatch.setenv("COLORFGBG", "0;15")
        assert theme.selected_theme() is theme.VX_LIGHT

    def test_colorfgbg_dark_bg(self, monkeypatch):
        monkeypatch.delenv("VX_THEME", raising=False)
        monkeypatch.setenv("COLORFGBG", "0;0")
        assert theme.selected_theme() is theme.VX_DARK


class TestApplyNamed:
    def test_named_aliases(self):
        assert theme.apply_named("dark").name == "vx-dark"
        assert theme.apply_named("light").name == "vx-light"
        assert theme.apply_named("").name == "vx-dark"

    def test_unknown_raises(self):
        with pytest.raises(ValueError):
            theme.apply_named("no-such-theme-xyz")

    def test_apply_theme_sets_current(self):
        theme.apply_theme(theme.VX_LIGHT)
        try:
            assert theme.current() is theme.VX_LIGHT
        finally:
            theme.apply_theme(theme.VX_DARK)


class TestSwarmPalette:
    def test_every_builtin_theme_colours_the_board(self):
        for built in (theme.VX_DARK, theme.VX_LIGHT):
            palette = built.swarm
            assert palette.accent.startswith("\x1b[")
            assert palette.working != palette.waiting  # a live state is not a parked one
            assert len(palette.people) >= 4
            assert len(set(palette.people)) == len(palette.people)

    def test_no_color_empties_the_board_palette(self, monkeypatch):
        monkeypatch.setenv("NO_COLOR", "1")
        monkeypatch.delenv("TERM", raising=False)
        theme.apply_theme(theme.VX_DARK)
        try:
            palette = theme.current().swarm
            assert palette.accent == ""
            assert palette.people == ()
        finally:
            monkeypatch.delenv("NO_COLOR", raising=False)
            theme.apply_theme(theme.VX_DARK)
