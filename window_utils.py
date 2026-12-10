# -*- coding: utf-8 -*-
"""Monitor-aware window placement, centering, and bounds persistence helpers."""
from __future__ import annotations

import ctypes
import sys

if sys.platform == "win32":
    import ctypes.wintypes as _wt

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", _wt.DWORD),
            ("rcMonitor", _wt.RECT),
            ("rcWork", _wt.RECT),
            ("dwFlags", _wt.DWORD),
        ]

_MONITOR_DEFAULTTONEAREST = 2
_DEFAULT_FRAME_PAD = (16, 44)


def get_monitor_work_area(
    x: int | None = None,
    y: int | None = None,
    *,
    hwnd: int | None = None,
    fallback_size: tuple[int, int] = (1920, 1080),
) -> tuple[int, int, int, int]:
    """Return active monitor's rcWork (left, top, right, bottom) avoiding taskbar."""
    if sys.platform == "win32":
        try:
            u32 = ctypes.windll.user32
            hmon = None
            if hwnd:
                hmon = u32.MonitorFromWindow(int(hwnd), _MONITOR_DEFAULTTONEAREST)
            if not hmon:
                px = int(x) if x is not None else 0
                py = int(y) if y is not None else 0
                hmon = u32.MonitorFromPoint(_wt.POINT(px, py), _MONITOR_DEFAULTTONEAREST)
            if hmon:
                mi = _MONITORINFO()
                mi.cbSize = ctypes.sizeof(_MONITORINFO)
                if u32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                    rc = mi.rcWork
                    if rc.right > rc.left and rc.bottom > rc.top:
                        return int(rc.left), int(rc.top), int(rc.right), int(rc.bottom)
        except Exception:
            pass
    fw, fh = int(fallback_size[0]), int(fallback_size[1])
    return 0, 0, max(320, fw), max(240, fh)


def sanitize_window_bounds_entry(raw) -> dict[str, int] | None:
    """Validate a single saved window bounds dict {w, h, x?, y?}."""
    if not isinstance(raw, dict):
        return None
    try:
        w = int(raw.get("w"))
        h = int(raw.get("h"))
    except (TypeError, ValueError):
        return None
    if isinstance(raw.get("w"), bool) or isinstance(raw.get("h"), bool):
        return None
    if w < 200 or h < 150 or w > 16384 or h > 16384:
        return None

    out: dict[str, int] = {"w": w, "h": h}
    if "x" in raw and "y" in raw:
        try:
            if isinstance(raw.get("x"), bool) or isinstance(raw.get("y"), bool):
                return out
            x = int(raw.get("x"))
            y = int(raw.get("y"))
            if -32768 <= x <= 32768 and -32768 <= y <= 32768:
                out["x"] = x
                out["y"] = y
        except (TypeError, ValueError):
            pass
    return out


def format_tk_geometry(w: int, h: int, x: int, y: int) -> str:
    """Format Tk geometry with explicit '+' prefixes so negative multi-monitor coords work."""
    return f"{int(w)}x{int(h)}+{int(x)}+{int(y)}"


def _clamp_size_and_pos(
    w: int,
    h: int,
    x: int,
    y: int,
    *,
    work_area: tuple[int, int, int, int],
    min_size: tuple[int, int] = (200, 150),
    frame_pad: tuple[int, int] = _DEFAULT_FRAME_PAD,
) -> tuple[int, int, int, int]:
    wl, wt, wr, wb = (int(v) for v in work_area)
    avail_w = max(200, (wr - wl) - int(frame_pad[0]))
    avail_h = max(150, (wb - wt) - int(frame_pad[1]))

    min_w = min(int(min_size[0]), avail_w)
    min_h = min(int(min_size[1]), avail_h)
    cw = max(min_w, min(int(w), avail_w))
    ch = max(min_h, min(int(h), avail_h))

    max_x = max(wl, wr - cw - int(frame_pad[0]))
    max_y = max(wt, wb - ch - int(frame_pad[1]))
    cx = max(wl, min(int(x), max_x))
    cy = max(wt, min(int(y), max_y))
    return cw, ch, cx, cy


def compute_centered_bounds(
    width: int,
    height: int,
    *,
    parent_rect: tuple[int, int, int, int] | None = None,
    work_area: tuple[int, int, int, int] = (0, 0, 1920, 1080),
    min_size: tuple[int, int] = (200, 150),
    frame_pad: tuple[int, int] = _DEFAULT_FRAME_PAD,
) -> tuple[int, int, int, int]:
    """Compute (w, h, x, y) centered on parent_rect (if valid) or work_area, clamped inside work_area."""
    wl, wt, wr, wb = (int(v) for v in work_area)
    avail_w = max(200, (wr - wl) - int(frame_pad[0]))
    avail_h = max(150, (wb - wt) - int(frame_pad[1]))
    min_w = min(int(min_size[0]), avail_w)
    min_h = min(int(min_size[1]), avail_h)
    cw = max(min_w, min(int(width), avail_w))
    ch = max(min_h, min(int(height), avail_h))

    if parent_rect is not None and parent_rect[2] > 1 and parent_rect[3] > 1:
        px, py, pw, ph = (int(v) for v in parent_rect)
        raw_x = px + (pw - cw) // 2
        raw_y = py + (ph - ch) // 2
    else:
        raw_x = wl + ((wr - wl) - cw) // 2
        raw_y = wt + ((wb - wt) - ch) // 2

    return _clamp_size_and_pos(
        cw,
        ch,
        raw_x,
        raw_y,
        work_area=work_area,
        min_size=min_size,
        frame_pad=frame_pad,
    )


def compute_restored_bounds(
    saved: dict | None,
    default_width: int,
    default_height: int,
    *,
    work_area: tuple[int, int, int, int] | None = None,
    min_size: tuple[int, int] = (200, 150),
    frame_pad: tuple[int, int] = _DEFAULT_FRAME_PAD,
) -> tuple[int, int, int, int]:
    """Restore saved window bounds onto nearest active monitor work area, or center on first launch."""
    clean = sanitize_window_bounds_entry(saved)
    if clean is not None and "x" in clean and "y" in clean:
        target_wa = work_area
        if target_wa is None:
            cx = clean["x"] + clean["w"] // 2
            cy = clean["y"] + clean["h"] // 2
            target_wa = get_monitor_work_area(cx, cy)
        return _clamp_size_and_pos(
            clean["w"],
            clean["h"],
            clean["x"],
            clean["y"],
            work_area=target_wa,
            min_size=min_size,
            frame_pad=frame_pad,
        )

    w = clean["w"] if clean is not None else int(default_width)
    h = clean["h"] if clean is not None else int(default_height)
    target_wa = work_area if work_area is not None else get_monitor_work_area()
    return compute_centered_bounds(
        w,
        h,
        work_area=target_wa,
        min_size=min_size,
        frame_pad=frame_pad,
    )


def _tk_screen_fallback(win) -> tuple[int, int]:
    try:
        return int(win.winfo_screenwidth()), int(win.winfo_screenheight())
    except Exception:
        return 1920, 1080


def place_main_window(
    win,
    *,
    default_width: int,
    default_height: int,
    saved_bounds: dict | None = None,
    min_size: tuple[int, int] = (200, 150),
) -> tuple[int, int, int, int]:
    """Position main Tk window without top-left flash, restoring or centering safely."""
    win.update_idletasks()
    fb = _tk_screen_fallback(win)
    clean = sanitize_window_bounds_entry(saved_bounds)
    if clean is not None and "x" in clean and "y" in clean:
        wa = get_monitor_work_area(
            clean["x"] + clean["w"] // 2,
            clean["y"] + clean["h"] // 2,
            fallback_size=fb,
        )
    else:
        wa = get_monitor_work_area(fallback_size=fb)
    w, h, x, y = compute_restored_bounds(
        saved_bounds,
        default_width,
        default_height,
        work_area=wa,
        min_size=min_size,
    )
    win.geometry(format_tk_geometry(w, h, x, y))
    win.deiconify()
    win.lift()
    return w, h, x, y


def capture_window_bounds(win) -> dict[str, int] | None:
    """Capture current window geometry when normal (neither minimized nor maximized)."""
    try:
        if not win.winfo_exists() or win.state() != "normal":
            return None
        w = int(win.winfo_width())
        h = int(win.winfo_height())
        x = int(win.winfo_x())
        y = int(win.winfo_y())
    except Exception:
        return None
    if w < 200 or h < 150:
        return None
    return {"w": w, "h": h, "x": x, "y": y}


def resolve_active_modal_parent(parent):
    """Return (active_modal_toplevel, True) if an active Tk grab exists, else (parent, False)."""
    if parent is None:
        return None, False
    try:
        cur = parent.grab_current()
        if cur is not None and cur.winfo_exists():
            return cur.winfo_toplevel(), True
    except Exception:
        pass
    return parent, False


def place_child_window(
    win,
    parent,
    *,
    width: int,
    height: int,
    min_size: tuple[int, int] | None = None,
    modal: bool = True,
) -> tuple[int, int, int, int]:
    """Center a Toplevel window over parent, clamped to parent's monitor work area."""
    win.update_idletasks()
    fb = _tk_screen_fallback(win)
    parent_rect: tuple[int, int, int, int] | None = None
    work_area: tuple[int, int, int, int] | None = None

    if parent is not None:
        try:
            if parent.winfo_exists() and parent.winfo_viewable():
                parent.update_idletasks()
                px = int(parent.winfo_x())
                py = int(parent.winfo_y())
                pw = int(parent.winfo_width())
                ph = int(parent.winfo_height())
                if pw > 1 and ph > 1:
                    parent_rect = (px, py, pw, ph)
                    work_area = get_monitor_work_area(
                        px + pw // 2,
                        py + ph // 2,
                        hwnd=parent.winfo_id(),
                        fallback_size=fb,
                    )
        except Exception:
            parent_rect = None

    if work_area is None:
        work_area = get_monitor_work_area(fallback_size=fb)

    eff_min = min_size if min_size is not None else (min(width, 200), min(height, 150))
    w, h, x, y = compute_centered_bounds(
        width,
        height,
        parent_rect=parent_rect,
        work_area=work_area,
        min_size=eff_min,
    )
    win.geometry(format_tk_geometry(w, h, x, y))
    win.deiconify()
    win.lift()
    if modal:
        prev_grab = None
        try:
            cur = win.grab_current()
            if cur is not None and cur is not win and cur.winfo_exists():
                prev_grab = cur
        except Exception:
            prev_grab = None
        try:
            win.grab_set()
        except Exception:
            pass
        if prev_grab is not None:
            def _restore_prev_grab(event, _win=win, _prev=prev_grab):
                if getattr(event, "widget", None) is not _win:
                    return
                try:
                    if _prev.winfo_exists():
                        _prev.grab_set()
                        if _prev.winfo_viewable():
                            _prev.lift()
                except Exception:
                    pass

            win.bind("<Destroy>", _restore_prev_grab, add="+")
    return w, h, x, y


def clamp_tooltip_position(
    x: int,
    y: int,
    tip_w: int,
    tip_h: int,
    *,
    anchor_x: int | None = None,
    anchor_y: int | None = None,
    work_area: tuple[int, int, int, int] | None = None,
) -> tuple[int, int]:
    """Keep hover tooltips inside the active monitor's work area."""
    if work_area is None:
        qx = anchor_x if anchor_x is not None else x
        qy = anchor_y if anchor_y is not None else y
        work_area = get_monitor_work_area(qx, qy)
    wl, wt, wr, wb = work_area
    nx = max(wl + 4, min(int(x), max(wl + 4, wr - int(tip_w) - 8)))
    ny = max(wt + 4, min(int(y), max(wt + 4, wb - int(tip_h) - 8)))
    return nx, ny
