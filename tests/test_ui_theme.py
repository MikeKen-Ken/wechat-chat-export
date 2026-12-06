# -*- coding: utf-8 -*-
"""Tests for the pure visual theme layer (ui_theme)."""
from __future__ import annotations

import os
import sys
import tkinter as tk
import unittest
from pathlib import Path
from tkinter import ttk
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import ui_theme  # noqa: E402


class ResolveModeTests(unittest.TestCase):
    def test_env_override_wins(self):
        for value in ("light", "dark", "classic", " DARK "):
            with mock.patch.dict(os.environ, {ui_theme.THEME_ENV_VAR: value}):
                self.assertEqual(ui_theme.resolve_mode(), value.strip().lower())

    def test_follows_windows_app_mode(self):
        with mock.patch.dict(os.environ, {ui_theme.THEME_ENV_VAR: ""}), \
                mock.patch.object(ui_theme, "_high_contrast_on", return_value=False):
            with mock.patch.object(ui_theme, "_system_prefers_dark", return_value=True):
                self.assertEqual(ui_theme.resolve_mode(), "dark")
            with mock.patch.object(ui_theme, "_system_prefers_dark", return_value=False):
                self.assertEqual(ui_theme.resolve_mode(), "light")

    def test_high_contrast_keeps_native_look(self):
        with mock.patch.dict(os.environ, {ui_theme.THEME_ENV_VAR: ""}), \
                mock.patch.object(ui_theme, "_high_contrast_on", return_value=True):
            self.assertEqual(ui_theme.resolve_mode(), "classic")


class PaletteTests(unittest.TestCase):
    def tearDown(self):
        ui_theme._mode = "classic"

    def test_light_palette_keeps_original_status_colors(self):
        ui_theme._mode = "light"
        self.assertEqual(ui_theme.color("muted"), "#6b7280")
        self.assertEqual(ui_theme.color("ok"), "#15803d")
        self.assertEqual(ui_theme.color("warn"), "#b45309")
        self.assertEqual(ui_theme.color("error"), "#b91c1c")
        self.assertEqual(ui_theme.color("accent"), "#1d4ed8")

    def test_dark_and_light_define_same_keys(self):
        self.assertEqual(set(ui_theme._LIGHT), set(ui_theme._DARK))

    def test_unknown_key_never_raises(self):
        ui_theme._mode = "dark"
        self.assertTrue(ui_theme.color("does-not-exist").startswith("#"))


class ApplyThemeTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()

    def tearDown(self):
        try:
            # Flush Tk's pending <<ThemeChanged>> idle callbacks before destroy.
            self.root.update_idletasks()
            self.root.destroy()
        except Exception:
            pass
        ui_theme._mode = "classic"

    def test_classic_leaves_native_theme_untouched(self):
        before = ttk.Style(self.root).theme_use()
        with mock.patch.dict(os.environ, {ui_theme.THEME_ENV_VAR: "classic"}):
            self.assertEqual(ui_theme.apply_theme(self.root), "classic")
        self.assertEqual(ttk.Style(self.root).theme_use(), before)
        self.assertEqual(ui_theme.accent_button_style(self.root), "TButton")

    def test_failure_falls_back_to_classic(self):
        before = ttk.Style(self.root).theme_use()
        broken = mock.MagicMock()
        broken.set_theme.side_effect = RuntimeError("boom")
        with mock.patch.dict(os.environ, {ui_theme.THEME_ENV_VAR: "dark"}), \
                mock.patch.dict(sys.modules, {"sv_ttk": broken}):
            self.assertEqual(ui_theme.apply_theme(self.root), "classic")
        self.assertEqual(ttk.Style(self.root).theme_use(), before)

    def test_light_and_dark_apply_sun_valley(self):
        for mode in ("light", "dark"):
            with mock.patch.dict(os.environ, {ui_theme.THEME_ENV_VAR: mode}):
                self.assertEqual(ui_theme.apply_theme(self.root), mode)
            self.assertEqual(ttk.Style(self.root).theme_use(), f"sun-valley-{mode}")
            self.assertEqual(ui_theme.accent_button_style(self.root), "Accent.TButton")
            # Accent button can actually be created with the returned style.
            ttk.Button(self.root, text="x", style=ui_theme.accent_button_style(self.root)).destroy()

    def test_style_text_widget_is_noop_in_classic(self):
        text = tk.Text(self.root)
        before = text.cget("background")
        ui_theme.style_text_widget(text)
        self.assertEqual(text.cget("background"), before)

    def test_fit_size_only_grows(self):
        frame = ttk.Frame(self.root, width=300, height=200)
        frame.pack()
        self.assertEqual(ui_theme.fit_size_to_content(frame, 960, 880), (960, 880))
        w, h = ui_theme.fit_size_to_content(frame, 100, 50)
        self.assertGreaterEqual(w, 300)
        self.assertGreaterEqual(h, 200)
        # Growth is capped so long dynamic labels can't blow the window up.
        self.assertEqual(ui_theme.fit_size_to_content(frame, 100, 50, max_size=(250, 150)), (250, 150))


if __name__ == "__main__":
    unittest.main()
