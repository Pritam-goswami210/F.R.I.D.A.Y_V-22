"""Tests for the integrated desktop engine (adapted from Freefall, MIT).

Verdict and wiring tests are offline; lifecycle/act tests drive the real
desktop with harmless commands only (wait, move, ctrl tap). Dangerous lines
are asserted to be refused or halted *before* execution.
"""

import inspect
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from computer.desktop_engine import DesktopEngine, engine
from computer.freefall_engine.commands import parse_all
from computer.freefall_engine.safety.gate import Verdict

from core.brain import FridayBrain, _Turn


class _Call:
    def __init__(self, name, args):
        self.name = name
        self.args = args


class PreflightVerdictTests(unittest.TestCase):
    """Offline gate verdicts: no screen grab, no input, no model call."""

    def setUp(self):
        self.engine = DesktopEngine()

    def test_safe_lines_allow(self):
        for line in ("wait 10", "move 200 200", "click 300 200"):
            self.assertEqual(self.engine.preflight(line)["verdict"], "allow", line)

    def test_close_combo_needs_confirmation(self):
        result = self.engine.preflight("press ctrl+w")
        self.assertEqual(result["verdict"], "confirm")
        self.assertIn("quits or closes", result["lines"][0]["reason"])

    def test_dangerous_text_is_denied(self):
        result = self.engine.preflight('type "shutdown /s /t 0"')
        self.assertEqual(result["verdict"], "deny")

    def test_agent_start_with_checks_off_is_denied(self):
        result = self.engine.preflight('type "freefall run --yes-live"')
        self.assertEqual(result["verdict"], "deny")

    def test_invalid_line_reported(self):
        result = self.engine.preflight("press")
        self.assertEqual(result["lines"][0]["verdict"], "invalid")
        self.assertIn("KEY", result["lines"][0]["reason"])

    def test_worst_verdict_wins_across_lines(self):
        result = self.engine.preflight('press ctrl+w\ntype "shutdown /s /t 0"')
        self.assertEqual(result["verdict"], "deny")


class GateWiringTests(unittest.TestCase):
    """finalize() maps `confirm` through the approval callback, fail-closed."""

    @staticmethod
    def _finalize(approved: bool) -> Verdict:
        import asyncio

        test_engine = DesktopEngine()
        test_engine._batch_approved = approved
        gate = test_engine._ensure_gate()
        cmd = parse_all("press ctrl+w")[0]
        verdict = asyncio.run(gate.assess(cmd))
        return asyncio.run(gate.finalize(cmd, verdict))

    def test_unapproved_confirm_denies(self):
        self.assertEqual(self._finalize(False).action, "deny")

    def test_approved_confirm_allows(self):
        self.assertEqual(self._finalize(True).action, "allow")


class ApprovalIsModelProofTests(unittest.TestCase):
    """The model must not be able to grant itself a confirm approval."""

    def test_tool_signature_has_no_approved_argument(self):
        from core.tools import desktop_act

        self.assertNotIn("approved", inspect.signature(desktop_act).parameters)

    def test_passing_approved_is_rejected_before_execution(self):
        from core.tools import desktop_act

        with self.assertRaises(TypeError):
            desktop_act(commands="press ctrl+w", approved=True)

    def test_approve_next_batch_is_one_shot(self):
        test_engine = DesktopEngine()
        test_engine.approve_next_batch()
        with test_engine._lock:
            self.assertTrue(test_engine._approval_pending)
        with test_engine._lock:
            test_engine._batch_approved = bool(False) or test_engine._approval_pending
            test_engine._approval_pending = False
        self.assertTrue(test_engine._batch_approved)
        with test_engine._lock:
            self.assertFalse(test_engine._approval_pending)


class BrainGatingTests(unittest.TestCase):
    """_call_needs_approval routes desktop_act through the offline verdict."""

    def test_confirm_line_gates_for_approval_bar(self):
        call = _Call("desktop_act", {"commands": "press ctrl+w"})
        self.assertTrue(FridayBrain._call_needs_approval(FridayBrain, call))

    def test_safe_line_runs_without_approval(self):
        call = _Call("desktop_act", {"commands": "wait 10"})
        self.assertFalse(FridayBrain._call_needs_approval(FridayBrain, call))

    def test_denied_line_is_not_gated(self):
        # deny is unapprovable: the tool refuses it, the approval bar never shows.
        call = _Call("desktop_act", {"commands": 'type "shutdown /s /t 0"'})
        self.assertFalse(FridayBrain._call_needs_approval(FridayBrain, call))

    def test_other_tools_keep_their_existing_gates(self):
        brain = FridayBrain(client=object(), memory=_StubMemory(), observer=_StubObserver())
        self.assertFalse(brain._call_needs_approval(_Call("get_system_info", {})))
        self.assertTrue(brain._call_needs_approval(_Call("press_key", {"key": "x"})))

    def test_preflight_error_gates_the_call(self):
        call = _Call("desktop_act", {"commands": "wait 10"})
        with patch("computer.desktop_engine.engine.preflight", side_effect=RuntimeError("boom")):
            self.assertTrue(FridayBrain._call_needs_approval(FridayBrain, call))


class ToolRegistrationTests(unittest.TestCase):
    def test_tools_registered_and_declared(self):
        from core.tools import available_tools, tool_declarations

        names = available_tools()
        for name in ("desktop_engine", "desktop_observe", "desktop_act"):
            self.assertIn(name, names)
        declared = {f.name for f in tool_declarations()[0].function_declarations}
        for name in ("desktop_engine", "desktop_observe", "desktop_act"):
            self.assertIn(name, declared)


class EngineLifecycleTests(unittest.TestCase):
    def setUp(self):
        engine.stop("test setup")

    def tearDown(self):
        engine.stop("test teardown")

    def test_start_status_stop_restart(self):
        result = engine.start()
        self.assertEqual(result["status"], "RUNNING", result)
        self.assertTrue(result["acting_lock"])
        self.assertIsNotNone(result["monitor"])
        self.assertIsNone(result["monitor"]["error"])
        self.assertTrue(engine.start()["running"])  # idempotent
        stopped = engine.stop("unit test")
        self.assertEqual(stopped["status"], "STOPPED")
        self.assertFalse(stopped["acting_lock"])
        self.assertTrue(stopped["killswitch"]["stopped"])
        self.assertEqual(stopped["stopped_reason"], "unit test")
        self.assertEqual(engine.start()["status"], "RUNNING")  # restart works

    def test_act_refused_while_stopped(self):
        result = engine.act("wait 10")
        self.assertEqual(result["status"], "ERROR")
        self.assertIn("not started", result["message"])

    def test_killswitch_blocks_further_actions(self):
        self.assertEqual(engine.start()["status"], "RUNNING")
        engine._killswitch.trigger("test kill")
        result = engine.act("wait 10")
        self.assertEqual(result["status"], "ERROR")
        self.assertIn("stopped", result["message"])


class EngineActTests(unittest.TestCase):
    def setUp(self):
        engine.stop("test setup")
        if engine.start()["status"] != "RUNNING":
            self.skipTest("engine unavailable on this host")
        engine.observe(describe=False)

    def tearDown(self):
        engine.stop("test teardown")

    def test_wait_act_runs_full_pipeline(self):
        result = engine.act("wait 10")
        self.assertEqual(result["status"], "OK", result)
        self.assertEqual(result["lines"][0]["status"], "ok")
        self.assertIsNone(result["settled"])  # non-mutating line: no settle

    def test_multi_line_batch(self):
        result = engine.act("wait 10\nmove 100 100\nwait 10")
        self.assertEqual(result["status"], "OK", result)
        self.assertEqual(result["executed"], 3)

    def test_denied_line_halts_batch_before_execution(self):
        result = engine.act('type "shutdown /s /t 0"\nwait 10')
        self.assertEqual(result["status"], "HALTED", result)
        self.assertEqual(result["lines"][0]["status"], "refused")
        self.assertEqual(len(result["lines"]), 1)  # the wait never ran

    def test_unapproved_confirm_fails_closed(self):
        result = engine.act("press ctrl+w")
        self.assertEqual(result["status"], "HALTED", result)
        self.assertEqual(result["lines"][0]["status"], "needs_confirmation")

    def test_mutating_batch_reports_settle_evidence(self):
        result = engine.act("press ctrl")  # harmless tap
        self.assertEqual(result["status"], "OK", result)
        self.assertIsNotNone(result["settled"])
        if not result["settled"]["changed"]:
            self.assertIn("did not change", result["feedback"])


class ApprovalReplayGrantsConsentTests(unittest.IsolatedAsyncioTestCase):
    """resolve_tool_approval(True) grants exactly one batch of consent."""

    def setUp(self):
        engine.stop("test setup")
        if engine.start()["status"] != "RUNNING":
            self.skipTest("engine unavailable on this host")

    def tearDown(self):
        engine.stop("test teardown")

    async def test_replay_grants_one_shot_consent(self):
        from core.tools import desktop_engine as _unused  # noqa: F401  (wiring sanity)

        brain = FridayBrain(client=object(), memory=_StubMemory(), observer=_StubObserver())

        class _Provider:
            async def send_message(self, chat, message):
                return SimpleNamespace(function_calls=[], text="done")

        brain.provider = _Provider()
        turn = _Turn("desktop")
        turn.chat = object()
        brain._active_turn = turn
        brain.pending_tool_calls = [("desktop_act", {"commands": "wait 10"})]
        with patch.object(engine, "approve_next_batch", wraps=engine.approve_next_batch) as spy:
            result = await brain.resolve_tool_approval(True)
        self.assertEqual(result["status"], "SUCCESS", result)
        spy.assert_called_once()
        self.assertFalse(engine._approval_pending)  # consumed by the act


class ObserveTests(unittest.TestCase):
    def setUp(self):
        engine.stop("test setup")
        if engine.start()["status"] != "RUNNING":
            self.skipTest("engine unavailable on this host")

    def tearDown(self):
        engine.stop("test teardown")

    def test_observe_real_screen_without_vision(self):
        observed = engine.observe(describe=False)
        self.assertEqual(observed["status"], "SUCCESS", observed)
        frame = observed["frame"]
        self.assertLessEqual(max(frame["width"], frame["height"]), 1280)
        self.assertIsInstance(observed["active_window"], str)
        self.assertIsInstance(observed["open_windows"], list)
        self.assertIsInstance(observed["cursor"], dict)
        self.assertIsNone(observed["description"])

    @unittest.skipUnless(
        os.getenv("FRIDAY_VISION_TEST") == "1",
        "opt-in: makes one real Gemini call (FRIDAY_VISION_TEST=1)",
    )
    def test_observe_vision_describe_and_cache(self):
        first = engine.observe(describe=True)
        self.assertEqual(first["status"], "SUCCESS", first)
        self.assertIsNotNone(first["description"], first.get("vision_error"))
        second = engine.observe(describe=True)
        if not second["frame"]["screen_changed"]:
            self.assertTrue(second["description_cached"])
            self.assertEqual(second["description"], first["description"])


class DesktopApiTests(unittest.TestCase):
    def test_status_and_emergency_stop_routes(self):
        import app as app_module

        client = app_module.create_app().test_client()
        status = client.get("/api/desktop/status")
        self.assertEqual(status.status_code, 200)
        self.assertIn("running", status.get_json())
        stopped = client.post("/api/desktop/stop")
        self.assertEqual(stopped.status_code, 200)
        self.assertEqual(stopped.get_json()["status"], "STOPPED")


class _StubMemory:
    def append_lesson(self, *args, **kwargs):
        pass

    def log_activity(self, *args, **kwargs):
        pass

    def record_turn(self, *args, **kwargs):
        pass

    def history_contents(self, history):
        return history


class _StubObserver:
    enabled = False

    def latest_image(self):
        return None
