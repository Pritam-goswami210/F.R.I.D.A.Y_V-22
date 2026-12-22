"""Friday's integrated desktop-control engine (adapted from Freefall, MIT).

FridayBrain owns the loop (UNDERSTAND -> OBSERVE -> PLAN -> ACT -> VERIFY ->
CONTINUE); this module owns desktop execution, safety and health behind one
internal interface:

    start()/stop()/status()  lifecycle, acting lock, Esc x2 kill switch
    observe()                on-demand capture -> change-gate facts + vision
    preflight()              offline SafetyGate verdict (allow|confirm|deny)
    act()                    gate -> vendored SendInput executor -> settle evidence

Runs in Friday's process: no background capture loop (the screen is grabbed on
demand), no model calls of its own (the risk decider is the offline
LocalDecider), no dependency on the external Freefall install.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import ctypes
import sys
import threading
import time
from typing import Any

from PIL import ImageGrab

from computer.freefall_engine import _win32
from computer.freefall_engine.act.backend import make_input_backend
from computer.freefall_engine.act.executor import Executor
from computer.freefall_engine.act.interrupt import UserInputMonitor
from computer.freefall_engine.capture.displays import cursor_position, pick_display
from computer.freefall_engine.capture.gate import ChangeGate, downscale, encode_jpeg
from computer.freefall_engine.clock import SessionClock
from computer.freefall_engine.commands import MUTATING, Rejected, parse_all
from computer.freefall_engine.safety import acting
from computer.freefall_engine.safety.gate import SafetyGate, Verdict
from computer.freefall_engine.safety.killswitch import KillSwitch
from computer.freefall_engine.types import Frame

# Same capture profile as upstream Freefall: long edge 1280, JPEG q70.
MAX_EDGE = 1280
JPEG_QUALITY = 70
# Bounded post-action settle window (upstream app_response_timeout_s default).
SETTLE_TIMEOUT_S = 1.5
SETTLE_POLL_S = 0.2
# Vision describe is an observation aid only; keep its stall budget small.
DESCRIBE_TIMEOUT_MS = 12_000
DESCRIBE_PROMPT = (
    "You are describing a screenshot for a text-only desktop automation agent "
    "that must act on it. Using {w}x{h} pixel coordinates, list concisely: "
    "(1) the active window/app if identifiable, (2) interactive elements "
    "visible (buttons, fields, tabs, links) with approximate pixel positions, "
    "(3) any dialog, error, or unexpected state. Factual only, no advice. "
    "Maximum 120 words."
)

# One worker for the gate/executor coroutines: _execute_tool runs sync on the
# shared event loop, so asyncio.run cannot run there.
_CORO_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="friday-engine"
)


def _dpi_consistency_note() -> str | None:
    """Why per-monitor awareness could not be set, if it actually matters.

    pyautogui sets system-aware mode at import (Friday already imports it),
    which blocks upstream's per-monitor call. System-aware pixel space equals
    physical pixels while display scaling is 100%, so the engine is consistent
    anyway; anything else gets a warning the user can act on.
    """
    try:
        shcore = ctypes.WinDLL("shcore")
        current = ctypes.c_int()
        shcore.GetProcessDpiAwareness(None, ctypes.byref(current))
        if current.value == 2:
            return None
        gdi32 = ctypes.WinDLL("gdi32")
        user32 = ctypes.WinDLL("user32")
        hdc = user32.GetDC(0)
        dpi = gdi32.GetDeviceCaps(hdc, 88)  # LOGPIXELSX
        user32.ReleaseDC(0, hdc)
        if dpi == 96:
            return None
        return (
            f"display scaling {round(dpi / 96 * 100)}% with system-aware DPI: "
            "screen coordinates may be virtualized"
        )
    except Exception as error:
        return f"could not verify DPI consistency: {error}"


def _run(coro: Any) -> Any:
    """Run an engine coroutine to completion from sync code."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    return _CORO_EXECUTOR.submit(asyncio.run, coro).result()


class DesktopEngine:
    """In-process desktop engine: lifecycle, observation, gated execution."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._running = False
        self._busy = False
        self._acting_ctx: Any | None = None
        self._clock: SessionClock | None = None
        self._killswitch: KillSwitch | None = None
        self._executor: Executor | None = None
        self._gate: SafetyGate | None = None
        self._monitor: UserInputMonitor | None = None
        self._change = ChangeGate()
        self._seq = 0
        self._last_frame: Frame | None = None
        self._last_act: dict[str, Any] | None = None
        self._desc_text: str | None = None
        self._vision_error: str | None = None
        self._vision_client: Any | None = None
        self._stopped_reason: str | None = None
        self._warnings: list[str] = []
        self._batch_approved = False
        self._approval_pending = False

    def approve_next_batch(self) -> None:
        """Record that the approval bar approved the next desktop_act (one-shot).

        Called only by the brain's approval replay — never exposed as a tool
        argument, so the model cannot grant itself an approval.
        """
        with self._lock:
            self._approval_pending = True

    # ---------------------------------------------------------------- lifecycle
    def start(self) -> dict[str, Any]:
        """Bring the engine up: DPI, acting lock, executor, gate, input monitor."""
        with self._lock:
            if self._running:
                return self.status()
            self._warnings = []
            # Must precede any ImageGrab so rects/injection share physical pixels.
            try:
                _win32.ensure_dpi_aware()
            except Exception:
                # Friday's own pyautogui import already fixed system-aware mode;
                # verify the pixel spaces still coincide, then let upstream's
                # once-flag pass (its re-check would raise on every later call).
                note = _dpi_consistency_note()
                if note:
                    self._warnings.append(note)
                _win32._DPI_AWARE = True
            try:
                self._acting_ctx = acting.acting()
                self._acting_ctx.__enter__()
            except Exception as error:
                self._acting_ctx = None
                return {
                    "status": "ERROR",
                    "message": f"another acting process holds the engine lock: {error}",
                }
            try:
                self._clock = SessionClock()
                self._killswitch = KillSwitch()
                self._executor = Executor(
                    make_input_backend(live=True), self._clock, self._killswitch, live=True
                )
                self._gate = SafetyGate(
                    decider=None, confirm=self._confirm, live=True, confirmations=True
                )
                monitor = UserInputMonitor(self._killswitch)
                monitor.start()
                if monitor.error:
                    raise RuntimeError(f"input monitor unavailable: {monitor.error}")
                self._executor.user_event_count = lambda: monitor.user_events
                self._monitor = monitor
            except Exception as error:
                self._release_all_locked()
                return {"status": "ERROR", "message": f"engine failed to start: {error}"}
            self._change = ChangeGate()
            self._seq = 0
            self._last_frame = None
            self._last_act = None
            self._desc_text = None
            self._vision_error = None
            self._stopped_reason = None
            self._approval_pending = False
            self._running = True
            return self.status()

    def stop(self, reason: str = "stopped by Friday") -> dict[str, Any]:
        """Stop the engine: abort in-flight actions, release keys, drop the lock."""
        with self._lock:
            if not self._running and self._acting_ctx is None:
                return self.status()
            if self._killswitch is not None:
                self._killswitch.trigger(reason)
            self._release_all_locked()
            self._stopped_reason = reason
            self._running = False
            return self.status()

    def emergency_stop(self, reason: str = "emergency stop") -> dict[str, Any]:
        """Alias used by the API route: same semantics as stop()."""
        return self.stop(reason)

    def status(self) -> dict[str, Any]:
        with self._lock:
            frame_info = None
            if self._last_frame is not None:
                frame_info = {
                    "seq": self._last_frame.seq,
                    "width": self._last_frame.width,
                    "height": self._last_frame.height,
                }
            monitor = None
            if self._monitor is not None:
                monitor = {
                    "running": self._monitor._thread is not None and self._monitor._thread.is_alive(),
                    "error": self._monitor.error,
                    "user_events": self._monitor.user_events,
                }
            kill = None
            if self._killswitch is not None:
                kill = {"stopped": self._killswitch.stopped, "reason": self._killswitch.reason}
            return {
                "status": "RUNNING" if self._running else "STOPPED",
                "running": self._running,
                "busy": self._busy,
                "stopped_reason": self._stopped_reason,
                "acting_lock": self._acting_ctx is not None,
                "monitor": monitor,
                "killswitch": kill,
                "frame": frame_info,
                "last_act": self._last_act,
                "vision_error": self._vision_error,
                "warnings": list(self._warnings),
            }

    def _release_all_locked(self) -> None:
        """Release held input and shut down monitor + acting lock (idempotent)."""
        if self._executor is not None:
            try:
                self._executor.release_all()
            except Exception:
                pass
        if self._monitor is not None:
            try:
                self._monitor.stop()
            except Exception:
                pass
            self._monitor = None
        if self._acting_ctx is not None:
            try:
                self._acting_ctx.__exit__(None, None, None)
            except Exception:
                pass
            self._acting_ctx = None

    # ---------------------------------------------------------------- capture
    def _capture(self) -> tuple[Frame, Any, bool, float]:
        """Grab the primary display on demand; downscale, change-gate, encode."""
        display = pick_display(0)
        x, y = int(display.x), int(display.y)
        w, h = int(display.width_pt), int(display.height_pt)
        img = ImageGrab.grab(bbox=(x, y, x + w, y + h), all_screens=True)
        small = downscale(img, MAX_EDGE)
        _keep, changed, score = self._change.check(small, time.monotonic())
        self._seq += 1
        clock = self._clock or SessionClock()
        frame = Frame(
            jpeg=encode_jpeg(small, JPEG_QUALITY),
            width=small.width,
            height=small.height,
            t=clock.now(),
            seq=self._seq,
            display=display,
            changed=changed,
            diff=score,
        )
        return frame, small, changed, score

    def _require_running(self) -> str | None:
        if not self._running:
            return "engine not started; call desktop_engine with op=start first"
        if self._killswitch is not None and self._killswitch.stopped:
            return (
                f"engine stopped ({self._killswitch.reason}); "
                "call desktop_engine with op=start to restart"
            )
        if self._monitor is None or self._monitor.error:
            return f"input monitor unavailable: {getattr(self._monitor, 'error', None)}"
        return None

    def observe(self, describe: bool = True) -> dict[str, Any]:
        """Capture now: active window, windows, cursor, change facts, vision."""
        error = self._require_running()
        if error:
            return {"status": "ERROR", "message": error}
        try:
            frame, _small, changed, score = self._capture()
        except Exception as error:
            return {"status": "ERROR", "message": f"capture failed: {error}"}
        self._last_frame = frame
        active, windows = self._active_windows()
        cursor: dict[str, Any] | None
        try:
            cx, cy = cursor_position()
            cursor = {"x": int(cx), "y": int(cy)}
        except Exception:
            cursor = None
        description = None
        description_cached = False
        if describe:
            if self._desc_text is not None and not changed:
                description, description_cached = self._desc_text, True
            else:
                text, vision_error = self._describe(frame)
                if text:
                    description = text
                self._vision_error = vision_error
        return {
            "status": "SUCCESS",
            "active_window": active,
            "open_windows": windows,
            "cursor": cursor,
            "frame": {
                "width": frame.width,
                "height": frame.height,
                "seq": frame.seq,
                "screen_changed": changed,
                "diff": round(score, 2),
            },
            "description": description,
            "description_cached": description_cached,
            "vision_error": self._vision_error,
            "last_act": self._last_act,
        }

    @staticmethod
    def _active_windows() -> tuple[str, list[str]]:
        if sys.platform != "win32":
            return "Unknown", []
        try:
            import pygetwindow as gw

            active = gw.getActiveWindow()
            active_title = (active.title or "").strip() if active else ""
            titles = [
                (w.title or "").strip()
                for w in gw.getAllWindows()
                if w.visible and (w.title or "").strip()
            ]
            return active_title or "Unknown", titles
        except Exception:
            return "Unknown", []

    # ----------------------------------------------------------------- vision
    def _describe(self, frame: Frame) -> tuple[str | None, str | None]:
        """One Gemini-flash describe of the frame; caches nothing on failure."""
        try:
            from google.genai import types as genai_types

            from config import MODEL_NAME, build_genai_client, get_api_key

            if self._vision_client is None:
                self._vision_client = build_genai_client(get_api_key())
            prompt = DESCRIBE_PROMPT.format(w=frame.width, h=frame.height)
            response = self._vision_client.models.generate_content(
                model=MODEL_NAME,
                contents=[
                    prompt,
                    genai_types.Part.from_bytes(data=frame.jpeg, mime_type="image/jpeg"),
                ],
                config=genai_types.GenerateContentConfig(
                    http_options=genai_types.HttpOptions(timeout=DESCRIBE_TIMEOUT_MS)
                ),
            )
            text = (response.text or "").strip()
            return (text or None), None
        except Exception as error:
            return None, str(error)

    # ------------------------------------------------------------------- gate
    def _held_keys(self) -> set[str]:
        held: set[str] = set()
        if self._gate is not None:
            held |= set(self._gate.held)
        if self._executor is not None:
            held |= set(getattr(self._executor.held, "keys", set()))
        return held

    def _ensure_gate(self) -> SafetyGate:
        with self._lock:
            if self._gate is None:
                self._gate = SafetyGate(
                    decider=None, confirm=self._confirm, live=True, confirmations=True
                )
            return self._gate

    async def _confirm(self, cmd: Any, verdict: Verdict) -> bool:
        # The approval bar already showed these exact command lines; a batch
        # only reaches finalize after preflight routed it through approval.
        return bool(self._batch_approved)

    def preflight(self, commands_text: str) -> dict[str, Any]:
        """Offline verdict for a command batch (works even when stopped)."""
        gate = self._ensure_gate()
        parsed = parse_all(commands_text)
        lines: list[dict[str, Any]] = []
        worst = "allow"
        for item in parsed:
            if isinstance(item, Rejected):
                lines.append({"line": item.raw, "verdict": "invalid", "reason": item.reason})
                continue
            verdict = _run(
                gate.assess(item, frame=self._last_frame, held=self._held_keys())
            )
            lines.append(
                {"line": item.raw, "verdict": verdict.action, "reason": verdict.reason}
            )
            if verdict.action == "deny":
                worst = "deny"
            elif verdict.action == "confirm" and worst != "deny":
                worst = "confirm"
        return {"verdict": worst, "lines": lines}

    # -------------------------------------------------------------------- act
    def act(self, commands_text: str, approved: bool = False) -> dict[str, Any]:
        """Parse -> gate -> execute -> settle. Halts the batch on deny/failure."""
        error = self._require_running()
        if error:
            return {"status": "ERROR", "message": error}
        with self._lock:
            if self._busy:
                return {"status": "ERROR", "message": "an action batch is already running"}
            self._busy = True
        try:
            return self._act_locked(commands_text, approved)
        finally:
            with self._lock:
                self._busy = False

    def _act_locked(self, commands_text: str, approved: bool) -> dict[str, Any]:
        if self._last_frame is None:
            try:
                frame, _small, _changed, _score = self._capture()
                self._last_frame = frame
            except Exception as error:
                return {"status": "ERROR", "message": f"capture failed: {error}"}
        frame = self._last_frame
        gate = self._ensure_gate()
        parsed = parse_all(commands_text, width=frame.width, height=frame.height)
        if not parsed:
            return {"status": "ERROR", "message": "no commands found in `commands`"}
        with self._lock:
            self._batch_approved = bool(approved) or self._approval_pending
            self._approval_pending = False
        results: list[dict[str, Any]] = []
        executed_mutating = False
        halted: str | None = None
        stopped_reason: str | None = None
        for item in parsed:
            if isinstance(item, Rejected):
                results.append(
                    {"line": item.raw, "status": "invalid", "reason": item.reason}
                )
                continue
            cmd = item
            verdict = _run(gate.assess(cmd, frame=frame, held=self._held_keys()))
            if verdict.action == "confirm" and not self._batch_approved:
                # Fail closed before finalize: the approval bar never approved
                # this batch, so the line must not run and must not be executed.
                results.append(
                    {
                        "line": cmd.raw,
                        "status": "needs_confirmation",
                        "reason": verdict.reason,
                    }
                )
                halted = "confirmation required (not approved)"
                break
            verdict = _run(gate.finalize(cmd, verdict))
            if verdict.action == "deny":
                results.append(
                    {"line": cmd.raw, "status": "refused", "reason": verdict.reason}
                )
                if cmd.verb in MUTATING:
                    halted = f"line refused by the safety gate: {verdict.reason}"
                    break
                continue
            try:
                result = _run(self._executor.execute(cmd, frame))
            except Exception as error:
                results.append({"line": cmd.raw, "status": "failed", "error": str(error)})
                if cmd.verb in MUTATING:
                    halted = f"action failed: {error}"
                    break
                continue
            if result.error:
                results.append(
                    {"line": cmd.raw, "status": "failed", "error": result.error}
                )
                if cmd.verb in MUTATING:
                    halted = f"action failed: {result.error}"
                    break
                continue
            results.append(
                {
                    "line": cmd.raw,
                    "status": "ok",
                    "verb": cmd.verb,
                    "events": len(result.events),
                    "injected": result.injected,
                }
            )
            if cmd.verb in MUTATING:
                executed_mutating = True
            if self._killswitch is not None and self._killswitch.stopped:
                stopped_reason = self._killswitch.reason
                break
        settled: dict[str, Any] | None = None
        feedback = ""
        if stopped_reason:
            feedback = f"stopped: {stopped_reason}"
        elif executed_mutating:
            settled = self._settle()
            if not settled["changed"]:
                feedback = (
                    "the screen did not change after the actions; "
                    "re-observe before retrying"
                )
        if halted:
            feedback = f"{feedback}; {halted}" if feedback else halted
        status = "STOPPED" if stopped_reason else ("HALTED" if halted else "OK")
        summary = {
            "status": status,
            "lines": results,
            "settled": settled,
            "feedback": feedback,
            "executed": sum(1 for r in results if r.get("status") == "ok"),
        }
        self._last_act = {
            "status": status,
            "executed": summary["executed"],
            "feedback": feedback,
        }
        return summary

    def _settle(self, timeout_s: float = SETTLE_TIMEOUT_S) -> dict[str, Any]:
        """Wait (bounded) for the screen to react to the last action."""
        deadline = time.monotonic() + timeout_s
        score = 0.0
        while time.monotonic() < deadline:
            try:
                _frame, _small, changed, score = self._capture()
            except Exception:
                break
            if changed:
                return {
                    "changed": True,
                    "waited_s": round(timeout_s - (deadline - time.monotonic()), 2),
                    "diff": round(score, 2),
                }
            time.sleep(SETTLE_POLL_S)
        return {"changed": False, "waited_s": round(timeout_s, 2), "diff": round(score, 2)}


engine = DesktopEngine()
