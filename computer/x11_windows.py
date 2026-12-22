"""Minimal pygetwindow-compatible shim over python-xlib for Linux.

pygetwindow 0.0.9 raises NotImplementedError at import on Linux, which used
to kill the whole app at startup. The controller only needs window listing,
titles, and activation — all available through the EWMH root-window
properties via python-xlib (already installed with pyautogui).
"""

from __future__ import annotations

from typing import Any

from Xlib import X, protocol
from Xlib.display import Display


class XlibWindow:
    """Duck-typed stand-in for pygetwindow's Win32Window."""

    def __init__(self, display: Any, window: Any) -> None:
        self._display = display
        self._window = window

    @property
    def title(self) -> str:
        for atom_name in ("_NET_WM_NAME", "WM_NAME"):
            try:
                prop = self._window.get_full_property(
                    self._display.intern_atom(atom_name), X.AnyPropertyType
                )
            except Exception:
                return ""
            if prop and prop.value:
                value = prop.value
                if isinstance(value, bytes):
                    return value.decode("utf-8", errors="replace").strip()
                return str(value).strip()
        return ""

    @property
    def visible(self) -> bool:
        try:
            return self._window.get_attributes().map_state == X.IsViewable
        except Exception:
            return False

    def activate(self) -> None:
        """Raise the window via the EWMH _NET_ACTIVE_WINDOW client message."""
        try:
            root = self._display.screen().root
            event = protocol.ClientMessage(
                window=self._window,
                client_type=self._display.intern_atom("_NET_ACTIVE_WINDOW"),
                data=(32, [1, X.CurrentTime, 0, 0, 0]),
            )
            root.send_event(
                event, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask
            )
            self._display.flush()
        except Exception:
            pass


def _connect() -> tuple[Any, Any]:
    display = Display()
    return display, display.screen().root


def _xid_to_window(display: Any, xid: int) -> XlibWindow | None:
    try:
        window = display.create_resource_object("window", xid)
        return XlibWindow(display, window)
    except Exception:
        return None


def getAllWindows() -> list[XlibWindow]:
    """All managed top-level windows (EWMH _NET_CLIENT_LIST)."""
    try:
        display, root = _connect()
        prop = root.get_full_property(
            display.intern_atom("_NET_CLIENT_LIST"), X.AnyPropertyType
        )
        if not prop or not prop.value:
            return []
        windows = [
            wrapper
            for xid in prop.value
            if (wrapper := _xid_to_window(display, int(xid))) is not None
        ]
        display.close()
        return windows
    except Exception:
        return []


def getActiveWindow() -> XlibWindow | None:
    """The currently focused window (EWMH _NET_ACTIVE_WINDOW), or None."""
    try:
        display, root = _connect()
        prop = root.get_full_property(
            display.intern_atom("_NET_ACTIVE_WINDOW"), X.AnyPropertyType
        )
        active = None
        if prop and prop.value:
            active = _xid_to_window(display, int(prop.value[0]))
        display.close()
        return active
    except Exception:
        return None
