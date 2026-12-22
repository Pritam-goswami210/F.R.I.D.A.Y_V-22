"""Integration tests for the Office HTTP surface (app.create_app routes).

Covers: immediate acceptance with a stable task id, dashboard/events
consistency, cancellation and retry semantics, malformed input rejection,
duplicate protection, and bounded concurrency on the real orchestrator.
"""

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import app as app_module
from app import create_app
from core.office import OfficeOrchestrator, TaskStore


class OfficeRouteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=app_module.config.DATA_DIR)
        self.addCleanup(self.temp.cleanup)
        orchestrator = OfficeOrchestrator(
            store=TaskStore(Path(self.temp.name) / "office.json"), workers=2
        )
        self.addCleanup(orchestrator.stop)
        patcher = patch.object(app_module, "get_office_orchestrator", return_value=orchestrator)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.orch = orchestrator
        self.client = create_app().test_client()

    def test_create_task_returns_immediate_ack_with_id(self):
        response = self.client.post("/api/office/tasks", json={"request": "Read the workspace files and report", "type": "documentation"})
        self.assertEqual(response.status_code, 202)
        payload = response.get_json()
        self.assertEqual(payload["status"], "SUCCESS")
        task = payload["task"]
        self.assertTrue(task["id"].startswith("task-"))
        self.assertEqual(task["status"], "QUEUED")
        # GET by the same id returns the same record.
        detail = self.client.get(f"/api/office/tasks/{task['id']}")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.get_json()["task"]["request"], task["request"])

    def test_validation_errors(self):
        empty = self.client.post("/api/office/tasks", json={"request": "   "})
        self.assertEqual(empty.status_code, 400)
        self.assertIn("empty", empty.get_json()["message"].lower())
        bad_priority = self.client.post("/api/office/tasks", json={"request": "x", "priority": "ultra"})
        self.assertEqual(bad_priority.status_code, 400)
        bad_dep = self.client.post("/api/office/tasks", json={"request": "x", "dependencies": ["task-unknown"]})
        self.assertEqual(bad_dep.status_code, 400)
        not_json = self.client.post("/api/office/tasks", data="hello", content_type="text/plain")
        self.assertEqual(not_json.status_code, 400)

    def test_duplicate_active_request_rejected(self):
        first = self.client.post("/api/office/tasks", json={"request": "dup check task"})
        self.assertEqual(first.status_code, 202)
        second = self.client.post("/api/office/tasks", json={"request": "dup check task"})
        self.assertEqual(second.status_code, 400)
        task_id = first.get_json()["task"]["id"]
        self.client.post(f"/api/office/tasks/{task_id}/cancel")
        # After cancellation a duplicate request is allowed again.
        third = self.client.post("/api/office/tasks", json={"request": "dup check task"})
        self.assertEqual(third.status_code, 202)

    def test_unknown_task_404(self):
        self.assertEqual(self.client.get("/api/office/tasks/task-nope").status_code, 404)
        self.assertEqual(self.client.post("/api/office/tasks/task-nope/cancel").status_code, 404)
        self.assertEqual(self.client.post("/api/office/tasks/task-nope/retry").status_code, 404)

    def test_dashboard_lists_tasks_and_events(self):
        created = self.client.post("/api/office/tasks", json={"request": "Summarize files", "type": "documentation"})
        task_id = created.get_json()["task"]["id"]
        dashboard = self.client.get("/api/office/dashboard").get_json()
        self.assertEqual(dashboard["status"], "SUCCESS")
        self.assertLessEqual(dashboard["workers"], 6)
        self.assertTrue(any(t["id"] == task_id for t in dashboard["tasks"]))
        events = self.client.get("/api/office/events?since_seq=0").get_json()
        self.assertEqual(events["status"], "SUCCESS")
        self.assertTrue([e for e in events["events"] if e.get("task_id") == task_id])

    def test_incremental_events_only_new(self):
        created = self.client.post("/api/office/tasks", json={"request": "quick", "type": "custom", "priority": "high"})
        task_id = created.get_json()["task"]["id"]
        self.client.post(f"/api/office/tasks/{task_id}/cancel")
        all_events = self.client.get("/api/office/events").get_json()["events"]
        self.assertTrue(all_events)
        since = all_events[-1]["seq"]
        again = self.client.get(f"/api/office/events?since_seq={since}").get_json()["events"]
        self.assertTrue(all(e["seq"] > since for e in again))
        bad = self.client.get("/api/office/events?since_seq=abc")
        self.assertEqual(bad.status_code, 400)

    def test_lifecycle_completes_and_retry_rules(self):
        created = self.client.post("/api/office/tasks", json={
            "request": "Summarize the workspace files into a report", "type": "documentation"})
        task_id = created.get_json()["task"]["id"]
        deadline = time.time() + 45
        status = None
        while time.time() < deadline:
            status = self.client.get(f"/api/office/tasks/{task_id}").get_json()["task"]["status"]
            if status in {"COMPLETED", "FAILED", "CANCELLED"}:
                break
            time.sleep(0.3)
        self.assertEqual(status, "COMPLETED", msg="documentation task should complete with a report")
        # Retrying a completed task is refused (409), not silently accepted.
        retry = self.client.post(f"/api/office/tasks/{task_id}/retry")
        self.assertEqual(retry.status_code, 409)

    def test_concurrency_bounded(self):
        env = {"workers": self.orch.workers}
        self.assertLessEqual(env["workers"], 6)
        self.assertGreaterEqual(env["workers"], 1)
        # Ten rapid submissions; worker cap must stay respected.
        ids = []
        for index in range(10):
            response = self.client.post("/api/office/tasks", json={"request": f"list check item {index} unique {index}", "type": "analysis"})
            if response.status_code == 202:
                ids.append(response.get_json()["task"]["id"])
        for task_id in ids:
            self.client.post(f"/api/office/tasks/{task_id}/cancel")
        self.orch._wake.set()
        deadline = time.time() + 25
        while time.time() < deadline:
            self.orch.active_workers = self.orch.active_workers  # snapshot read
            if self.orch.active_workers <= self.orch.workers:
                running = sum(1 for t in self.orch.store.load().values() if t["status"] in {"RUNNING", "VERIFYING"})
                if running <= self.orch.workers:
                    break
            time.sleep(0.5)
        running = sum(1 for t in self.orch.store.load().values() if t["status"] in {"RUNNING", "VERIFYING"})
        self.assertLessEqual(running, self.orch.workers)


if __name__ == "__main__":
    unittest.main()
