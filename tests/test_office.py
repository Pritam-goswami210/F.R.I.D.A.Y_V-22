"""Unit tests for the Office task orchestrator (core.office).

These are offline, deterministic tests: they exercise validation, the
validated state machine, dependency scheduling, cancellation, retry, and
task record persistence without any network or model calls.
"""

import json
import tempfile
import time
import unittest
from pathlib import Path

from core.office import (
    OfficeError,
    OfficeOrchestrator,
    JsonStore,
    TaskStore,
    _valid_transition,
)


class TaskStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "office_tasks.json"

    def test_roundtrip_and_trim(self):
        store = TaskStore(self.path)
        for index in range(10):
            store.put({"id": f"t{index}", "request": "r", "status": "COMPLETED", "created_ts": index})
        again = TaskStore(self.path)
        tasks = again.load()
        self.assertEqual(len(tasks), 10)
        self.assertEqual(tasks["t5"]["request"], "r")

    def test_corrupt_file_loads_empty(self):
        self.path.write_text("{not json", encoding="utf-8")
        store = TaskStore(self.path)
        self.assertEqual(store.load(), {})


class OrchestratorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.orch = OfficeOrchestrator(store=TaskStore(Path(self.temp.name) / "t.json"), workers=2)
        self.orch.agent_store = JsonStore(Path(self.temp.name) / "agents.json", [])
        self.addCleanup(self.orch.stop)

    def test_validation_rejects_bad_input(self):
        with self.assertRaises(OfficeError):
            self.orch.create_task("   ")
        with self.assertRaises(OfficeError):
            self.orch.submit({"request": "x", "priority": "ultra"})
        with self.assertRaises(OfficeError):
            self.orch.submit({"request": "x", "type": "quantum"})
        with self.assertRaises(OfficeError):
            self.orch.submit({"request": "x", "dependencies": ["task-nope"]})

    def test_duplicate_active_task_rejected(self):
        first = self.orch.create_task("duplicate me")
        with self.assertRaises(OfficeError) as ctx:
            self.orch.create_task("duplicate me")
        self.assertIn(first["id"], str(ctx.exception))
        self.orch.cancel(first["id"])
        # After cancellation the same request can be submitted again.
        second = self.orch.create_task("duplicate me")
        self.assertNotEqual(first["id"], second["id"])

    def test_state_transitions_are_validated(self):
        # QUEUED -> COMPLETED is not a legal jump.
        self.assertFalse(_valid_transition("QUEUED", "COMPLETED"))
        self.assertTrue(_valid_transition("QUEUED", "PLANNING"))
        self.assertTrue(_valid_transition("QUEUED", "CANCELLED"))
        self.assertTrue(_valid_transition("RUNNING", "VERIFYING"))
        self.assertTrue(_valid_transition("VERIFYING", "FAILED"))
        self.assertFalse(_valid_transition("COMPLETED", "RUNNING"))

    def test_task_completes_with_real_outputs(self):
        auth = self.orch.create_task("Summarize the workspace files into a report", task_type="documentation")
        task_id = auth["id"]
        deadline = time.time() + 30
        while time.time() < deadline:
            task = self.orch.public_task(task_id)
            if task["status"] in {"COMPLETED", "FAILED", "CANCELLED"}:
                break
            time.sleep(0.2)
        task = self.orch.public_task(task_id)
        self.assertEqual(task["status"], "COMPLETED", msg=task.get("error"))
        kinds = [o["kind"] for o in task["outputs"]]
        self.assertIn("report", kinds)
        self.assertTrue(task["verification"]["verified"])
        events = [e["kind"] for e in task["events"]]
        self.assertIn("plan", events)
        self.assertIn("stage", events)

    def test_cancel_running_task_does_not_complete(self):
        # Submit and cancel immediately: the request must end CANCELLED or
        # FAILED (an honest stop), never COMPLETED silently afterwards.
        auth = self.orch.create_task("Analyze the whole project: inspect files, vault, and report", task_type="analysis")
        task_id = auth["id"]
        result = self.orch.cancel(task_id)
        self.assertEqual(result["status"], "SUCCESS")
        deadline = time.time() + 20
        while time.time() < deadline:
            status = self.orch.public_task(task_id)["status"]
            if status == "CANCELLED":
                break
            time.sleep(0.2)
        final = self.orch.public_task(task_id)
        self.assertNotEqual(final["status"], "COMPLETED")
        self.assertIn(final["status"], {"CANCELLED", "FAILED"})

    def test_failed_task_can_retry_and_cancel_unknown(self):
        auth = self.orch.create_task("nothing that should ever run here", task_type="custom")
        task_id = auth["id"]
        # Cancel unknown id errors cleanly.
        with self.assertRaises(OfficeError):
            self.orch.cancel("task-does-not-exist")
        self.orch.cancel(task_id)
        # Cancel twice: second reports already terminal.
        again = self.orch.cancel(task_id)
        self.assertEqual(again["status"], "ERROR")
        # Retry only allowed for FAILED.
        result = self.orch.retry(task_id)
        self.assertEqual(result["status"], "ERROR")
        self.orch.store.put({**self.orch.store.get(task_id), "status": "FAILED"})
        result = self.orch.retry(task_id)
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(self.orch.public_task(task_id)["status"], "QUEUED")

    def test_events_reached_via_stream(self):
        auth = self.orch.create_task("quick local note check", task_type="custom")
        self.orch.cancel(auth["id"])
        events = self.orch.event_stream(task_id=auth["id"])
        kinds = [e["kind"] for e in events]
        self.assertIn("task_created", kinds)

    def test_external_chat_task_tracks_real_result_without_dispatching_worker(self):
        task = self.orch.begin_external_task("Research the project architecture", source="chat")
        task_id = task["id"]
        self.assertEqual(task["status"], "RUNNING")
        self.assertEqual(self.orch.active_workers, 0)
        self.orch.update_external_task(task_id, "BLOCKED", message="Waiting for approval.")
        self.assertEqual(self.orch.public_task(task_id)["status"], "BLOCKED")
        self.orch.update_external_task(task_id, "RUNNING", message="Approval received.")
        final = self.orch.update_external_task(task_id, "COMPLETED", response="Verified answer.")
        self.assertEqual(final["status"], "COMPLETED")
        self.assertTrue(final["verification"]["verified"])
        self.assertEqual(final["outputs"][-1]["kind"], "assistant_response")

    def test_configured_profile_is_selected_for_matching_capability(self):
        profile = self.orch.create_agent({"name": "Scout", "template": "researcher"})
        task = self.orch.create_task("Find the latest project references", task_type="research")
        self.assertIn(profile["id"], task["assigned"])


    def test_failed_stage_is_retried_not_skipped(self):
        """A raising stage must re-run itself before the task is failed.

        Regression: the stage loop used to `continue` past the failed step,
        so the retry never happened and the task silently lost that stage.
        """
        from unittest import mock

        calls = {"count": 0}

        def flaky_search(query, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("simulated transient search outage")
            return {
                "status": "SUCCESS",
                "provider": "brave",
                "query": query,
                "results": [{
                    "title": "Python 3.14 released",
                    "url": "https://www.python.org/downloads/",
                    "source": "python.org",
                    "snippet": "Latest stable release.",
                    "published_date": None,
                    "relevance": None,
                }],
            }

        with mock.patch("core.office.search_web", side_effect=flaky_search):
            task = self.orch.create_task("Search the web for the newest Python release", task_type="research")
            task_id = task["id"]
            deadline = time.time() + 30
            while time.time() < deadline:
                status = self.orch.public_task(task_id)["status"]
                if status in {"COMPLETED", "FAILED", "CANCELLED"}:
                    break
                time.sleep(0.2)
            final = self.orch.public_task(task_id)

        self.assertEqual(final["status"], "COMPLETED", msg=final.get("error"))
        self.assertEqual(calls["count"], 2, "the failed web_search stage must run again")
        self.assertIn("retry", [e["kind"] for e in final["events"]])
        self.assertIn("search_results", [o["kind"] for o in final["outputs"]])


if __name__ == "__main__":
    unittest.main()
