# -*- coding: utf-8 -*-
"""Pure visual theme layer for the Tkinter GUI (no business logic).

- Applies the Sun Valley ttk theme (Windows 11 Fluent look, ``sv-ttk``).
- Follows the Windows "app mode" (light / dark) at startup.
- Provides a semantic color palette so hard-coded status colors stay readable
  in both light and dark mode.

Every entry point is fail-safe: if anything goes wrong the GUI silently keeps
Tk's original native look, so styling can never block the app from starting.

Override for troubleshooting: set environment variable ``WCE_UI_THEME`` to
``light`` / ``dark`` / ``classic`` (``classic`` = original native look).
"""
from __future__ import annotations

import ctypes
import os
import sys
import tkinter as tk
from tkinter import font as tkfont
from tkinter import ttk

UI_FONT_FAMILY = "Microsoft YaHei UI"
THEME_ENV_VAR = "WCE_UI_THEME"

# Light values are exactly the colors the GUI used before theming, so light
# mode keeps the same semantic colors users are already familiar with.
_LIGHT = {
    "text": "#1c1c1c",
    "strong": "#111827",
    "heading": "#1f2937",
    "soft": "#374151",
    "secondary": "#4b5563",
    "muted": "#6b7280",
    "transcript": "#555555",
    "accent": "#1d4ed8",
    "ok": "#15803d",
    "warn": "#b45309",
    "error": "#b91c1c",
    "error_strong": "#991b1b",
    "error_bg": "#fef2f2",
    "warn_bg": "#fffbeb",
    "tooltip_bg": "#1f2937",
    "tooltip_fg": "#f9fafb",
    "divider": "#B8B8B8",
    "surface": "#ffffff",
    "border": "#d4d4d4",
    "focus": "#005fb8",
    "select_bg": "#2f60d8",
    "select_fg": "#ffffff",
}

_DARK = {
    "text": "#f3f3f3",
    "strong": "#f3f4f6",
    "heading": "#f3f4f6",
    "soft": "#d1d5db",
    "secondary": "#c2c7d0",
    "muted": "#9ca3af",
    "transcript": "#a8a8a8",
    "accent": "#7ab4ff",
    "ok": "#4ade80",
    "warn": "#fbbf24",
    "error": "#f87171",
    "error_strong": "#fca5a5",
    "error_bg": "#3a1f1f",
    "warn_bg": "#3a3016",
    "tooltip_bg": "#2b2b2b",
    "tooltip_fg": "#f3f3f3",
    "divider": "#4a4a4a",
    "surface": "#232323",
    "border": "#3d3d3d",
    "focus": "#57c8ff",
    "select_bg": "#2f60d8",
    "select_fg": "#ffffff",
}

_PALETTES = {"light": _LIGHT, "dark": _DARK, "classic": _LIGHT}

# Pixel sizes (negative = px in Tk) for the Sun Valley named fonts, re-targeted
# to a CJK-capable UI font so Chinese text never falls back to a random font.
_SV_FONT_SIZES = {
    "SunValleyCaptionFont": (-12, "normal"),
    "SunValleyBodyFont": (-13, "normal"),
    "SunValleyBodyStrongFont": (-13, "bold"),
    "SunValleyBodyLargeFont": (-16, "normal"),
    "SunValleySubtitleFont": (-18, "bold"),
    "SunValleyTitleFont": (-24, "bold"),
    "SunValleyTitleLargeFont": (-32, "bold"),
    "SunValleyDisplayFont": (-48, "bold"),
}

_mode = "classic"


def current_mode() -> str:
    """Return the active mode: ``light``, ``dark`` or ``classic``."""
    return _mode


def is_dark() -> bool:
    return _mode == "dark"


def color(name: str) -> str:
    """Semantic color for the active mode (falls back to the light palette)."""
    pal = _PALETTES.get(_mode, _LIGHT)
    return pal.get(name) or _LIGHT.get(name) or "#000000"


def _system_prefers_dark() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
        return int(value) == 0
    except Exception:
        return False


def _high_contrast_on() -> bool:
    if sys.platform != "win32":
        return False
    try:
        class _HIGHCONTRASTW(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_uint),
                ("dwFlags", ctypes.c_uint),
                ("lpszDefaultScheme", ctypes.c_wchar_p),
            ]

        hc = _HIGHCONTRASTW()
        hc.cbSize = ctypes.sizeof(_HIGHCONTRASTW)
        # SPI_GETHIGHCONTRAST = 0x0042, HCF_HIGHCONTRASTON = 0x1
        if ctypes.windll.user32.SystemParametersInfoW(0x0042, hc.cbSize, ctypes.byref(hc), 0):
            return bool(hc.dwFlags & 0x1)
    except Exception:
        pass
    return False


def resolve_mode() -> str:
    """Decide which mode to use: env override > high contrast > Windows app mode."""
    env = (os.environ.get(THEME_ENV_VAR) or "").strip().lower()
    if env in {"light", "dark", "classic"}:
        return env
    if _high_contrast_on():
        # Respect accessibility settings: native widgets honor high contrast.
        return "classic"
    return "dark" if _system_prefers_dark() else "light"


def _tune_fonts(root: tk.Misc) -> None:
    for name, (size, weight) in _SV_FONT_SIZES.items():
        try:
            tkfont.nametofont(name, root=root).configure(
                family=UI_FONT_FAMILY, size=size, weight=weight
            )
        except Exception:
            pass


def _tune_styles(root: tk.Misc) -> None:
    style = ttk.Style(root)
    try:
        body = tkfont.nametofont("SunValleyBodyFont", root=root)
        style.configure("Treeview", rowheight=int(body.metrics("linespace")) + 4)
    except Exception:
        pass
    # Slightly denser than stock Sun Valley so this information-dense window
    # keeps roughly its original footprint.
    for name, opts in (
        ("TLabelframe.Label", {"font": "SunValleyBodyStrongFont"}),
        ("TCheckbutton", {"padding": 2}),
        ("TRadiobutton", {"padding": 2}),
        ("TButton", {"padding": (6, 1, 6, 2)}),
        ("Accent.TButton", {"padding": (6, 1, 6, 2)}),
    ):
        try:
            style.configure(name, **opts)
        except Exception:
            pass


def fit_size_to_content(
    content: tk.Misc,
    width: int,
    height: int,
    *,
    max_size: tuple[int, int] | None = None,
) -> tuple[int, int]:
    """Grow (never shrink) a window size so ``content``'s requested size fits.

    ``max_size`` caps the growth so unusually long dynamic labels can't blow
    the window up to the full screen width.
    """
    try:
        content.update_idletasks()
        req_w, req_h = int(content.winfo_reqwidth()), int(content.winfo_reqheight())
        if max_size is not None:
            req_w, req_h = min(req_w, int(max_size[0])), min(req_h, int(max_size[1]))
        return max(int(width), req_w), max(int(height), req_h)
    except Exception:
        return int(width), int(height)


def _set_dark_title_bar(win: tk.Misc) -> None:
    if sys.platform != "win32":
        return
    try:
        # Private DLL instances so argtypes never leak to other ctypes users.
        user32 = ctypes.WinDLL("user32")
        dwm = ctypes.WinDLL("dwmapi")
        user32.GetParent.restype = ctypes.c_void_p
        user32.GetParent.argtypes = [ctypes.c_void_p]
        hwnd = user32.GetParent(win.winfo_id()) or win.winfo_id()
        value = ctypes.c_int(1)
        dwm.DwmSetWindowAttribute.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint,
        ]
        # DWMWA_USE_IMMERSIVE_DARK_MODE: 20 on Win10 20H1+/Win11, 19 on older builds.
        for attr in (20, 19):
            if dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(value), ctypes.sizeof(value)) == 0:
                break
        user32.SetWindowPos.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, ctypes.c_uint,
        ]
        # SWP_NOSIZE|SWP_NOMOVE|SWP_NOZORDER|SWP_NOACTIVATE|SWP_FRAMECHANGED
        user32.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020)
    except Exception:
        pass


def _install_dark_title_bars(root: tk.Misc) -> None:
    def _on_map(event):
        try:
            w = event.widget
            if isinstance(w, (tk.Tk, tk.Toplevel)) and not getattr(w, "_wce_dark_tb", False):
                w._wce_dark_tb = True
                _set_dark_title_bar(w)
        except Exception:
            pass

    try:
        root.bind_class("Tk", "<Map>", _on_map, add="+")
        root.bind_class("Toplevel", "<Map>", _on_map, add="+")
    except Exception:
        pass


def apply_theme(root: tk.Tk) -> str:
    """Apply the modern theme to ``root``; returns the mode actually applied.

    Never raises. On any failure the original native look is kept (``classic``).
    """
    global _mode
    mode = resolve_mode()
    if mode == "classic":
        _mode = "classic"
        return _mode
    try:
        import sv_ttk

        sv_ttk.set_theme(mode, root)
    except Exception:
        _mode = "classic"
        return _mode
    _mode = mode
    _tune_fonts(root)
    _tune_styles(root)
    if mode == "dark":
        _install_dark_title_bars(root)
    return _mode


def _theme_active(widget: tk.Misc) -> bool:
    try:
        return str(ttk.Style(widget).theme_use()).startswith("sun-valley")
    except Exception:
        return False


def accent_button_style(widget: tk.Misc) -> str:
    """``Accent.TButton`` when the modern theme is active, else plain ``TButton``."""
    return "Accent.TButton" if _theme_active(widget) else "TButton"


def style_text_widget(widget: tk.Text, *, font_size: int = 9) -> None:
    """Give a classic ``tk.Text`` a flat, theme-matching look (no-op in classic)."""
    if not _theme_active(widget):
        return
    try:
        widget.configure(
            background=color("surface"),
            foreground=color("text"),
            insertbackground=color("text"),
            selectbackground=color("select_bg"),
            selectforeground=color("select_fg"),
            relief="flat",
            borderwidth=0,
            highlightthickness=1,
            highlightbackground=color("border"),
            highlightcolor=color("focus"),
            padx=8,
            pady=6,
            font=(UI_FONT_FAMILY, font_size),
        )
    except Exception:
        pass
