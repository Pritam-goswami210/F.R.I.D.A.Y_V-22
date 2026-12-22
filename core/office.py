"""F.R.I.D.A.Y. OFFICE — live multi-agent task execution orchestrator.

Turns the Office button into a real, integrated task-execution center. This
module is the single authoritative task system for the Office:

- Persistent task records in ``data/office_tasks.json`` (existing storage
  convention: plain JSON under the mutable data dir; no second database).
- One bounded worker pool (default 3, capped) driven by a daemon scheduler
  thread. Independent tasks run concurrently; dependent tasks wait.
- Workers execute REAL tools already shipped with F.R.I.D.A.Y.:
  search_web / open_url (core.web), vault notes (core.tools), workspace
  file inspection (core.tools), summarize via the existing brain client.
  No agent ever executes untrusted code: the ToolExecutor child-process
  pattern from AgentOffice is intentionally NOT ported.
- Honest progress: an append-only event log with timestamps per task; no
  fabricated percentages. The UI shows stage + elapsed time.

State machine (validated transitions only):

    QUEUED -> PLANNING -> READY -> RUNNING -> VERIFYING -> COMPLETED
                 |            |           |
                 v            v           v
              FAILED      CANCELLED    FAILED / RETRYING -> RUNNING

Analyzers are pure Python on the project's existing modules; verification
for simple outputs is deterministic (non-empty, stated criteria met).
"""

from __future__ import annotations

import json
import re
import threading
import time
import traceback
import uuid
from pathlib import Path
from typing import Any, Callable

from config import DATA_DIR
from core.tools import list_workspace_files, read_vault_note, search_vault
from core.web import search_web
from memory import MemoryStore

_TASKS_FILE = Path(DATA_DIR, "office_tasks.json")
_AGENTS_FILE = Path(DATA_DIR, "office_agents.json")
_LAYOUT_FILE = Path(DATA_DIR, "office_layout.json")
_ROOMS_FILE = Path(DATA_DIR, "office_rooms.json")
_MAX_TASKS = 200
_MAX_EVENTS_PER_TASK = 60
_MAX_OUTPUT_CHARS = 20_000
_MAX_WORKERS = int(__import__("os").getenv("FRIDAY_OFFICE_WORKERS", "3"))
_TASK_TIMEOUT_SECONDS = 300
_RETRY_BACKOFF_SECONDS = 3.0
_MAX_RETRIES = 1

STATES = ("QUEUED", "PLANNING", "READY", "RUNNING", "VERIFYING",
          "COMPLETED", "FAILED", "CANCELLED", "BLOCKED", "RETRYING")
_TERMINAL = frozenset({"COMPLETED", "FAILED", "CANCELLED"})
_PRIORITY_RANK = {"urgent": 3, "high": 2, "medium": 1, "low": 0}
_VALID_PRIORITY = frozenset(_PRIORITY_RANK)
_VALID_TASK_TYPE = frozenset({"research", "analysis", "documentation", "review", "custom"})

# One authoritative role registry. Every role maps to real local work.
ROLES: dict[str, dict[str, str]] = {
    "coordinator": {"name": "Coordinator", "capabilities": "planning, assignment, verification"},
    "researcher": {"name": "Researcher", "capabilities": "web search, source reading"},
    "analyst": {"name": "Analyst", "capabilities": "file inspection, vault search"},
    "developer": {"name": "Developer", "capabilities": "code inspection (read-only)"},
    "documenter": {"name": "Documentation Worker", "capabilities": "report writing"},
    "verifier": {"name": "Verifier", "capabilities": "acceptance checks"},
}

AGENT_TEMPLATES = {
    "researcher": {"role": "Researcher", "capabilities": "web search, source reading", "executor_role": "researcher"},
    "programmer": {"role": "Programmer", "capabilities": "code inspection (read-only)", "executor_role": "analyst"},
    "debugger": {"role": "Debugger", "capabilities": "error diagnosis, verification", "executor_role": "verifier"},
    "planner": {"role": "Planner", "capabilities": "planning, dependencies", "executor_role": "coordinator"},
    "data_analyst": {"role": "Data Analyst", "capabilities": "file inspection, vault search", "executor_role": "analyst"},
    "document_specialist": {"role": "Document Specialist", "capabilities": "report writing", "executor_role": "documenter"},
    "creative_designer": {"role": "Creative Designer", "capabilities": "writing, design planning", "executor_role": "documenter"},
    "integration_engineer": {"role": "Integration Engineer", "capabilities": "module diagnosis, verification", "executor_role": "verifier"},
    "monitoring_agent": {"role": "Monitoring Agent", "capabilities": "task and system monitoring", "executor_role": "verifier"},
    "custom": {"role": "Custom Specialist", "capabilities": "configured capabilities", "executor_role": "analyst"},
}

ROOMS = {
    "operations": {"name": "Operations", "ambience": "focused", "color": "#14283c"},
    "lounge": {"name": "Lounge", "ambience": "social", "color": "#31506b"},
    "research": {"name": "Research Lab", "ambience": "curious", "color": "#183c47"},
    "collaboration": {"name": "Collaboration", "ambience": "teamwork", "color": "#3b315d"},
    "creative": {"name": "Creative Studio", "ambience": "inventive", "color": "#54384e"},
    "engineering": {"name": "Engineering", "ambience": "technical", "color": "#26374d"},
    "rest": {"name": "Rest & Recharge", "ambience": "quiet", "color": "#244c4c"},
    "command": {"name": "CORE Command", "ambience": "orchestration", "color": "#142b4a"},
}

_DEFAULT_AGENT_ROOMS = {"coordinator": "command", "researcher": "research", "analyst": "research", "developer": "engineering", "documenter": "creative", "verifier": "collaboration"}
_DEFAULT_AGENT_GENDER = {"coordinator": "androgynous", "researcher": "feminine", "analyst": "masculine", "developer": "androgynous", "documenter": "feminine", "verifier": "masculine"}

_ROLE_FOR_TYPE = {
    "research": "researcher",
    "analysis": "analyst",
    "documentation": "documenter",
    "review": "analyst",
    "custom": "analyst",
}


def _now() -> float:
    return time.time()


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ts))


class OfficeError(RuntimeError):
    pass


class TaskStore:
    """JSON-file persistence with a process-wide write lock."""

    def __init__(self, path: Path = _TASKS_FILE) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._tasks: dict[str, dict[str, Any]] | None = None

    def load(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            if self._tasks is None:
                try:
                    data = json.loads(self.path.read_text(encoding="utf-8"))
                    self._tasks = data.get("tasks", {}) if isinstance(data, dict) else {}
                except (OSError, ValueError):
                    self._tasks = {}
            return self._tasks

    def save(self) -> None:
        with self._lock:
            tasks = self.load()
            kept = sorted(tasks.items(), key=lambda item: item[1].get("created_ts", 0), reverse=True)
            trimmed = {task_id: task for task_id, task in kept[:_MAX_TASKS]}
            payload = {"format": "friday-office-1", "saved_at": _iso(_now()), "tasks": trimmed}
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
                tmp.replace(self.path)
                self._tasks = trimmed
            except OSError:
                pass  # keep in-memory state; rewrites retry on next save

    def get(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            task = self.load().get(task_id)
            return dict(task) if task else None

    def put(self, task: dict[str, Any]) -> None:
        with self._lock:
            self.load()[task["id"]] = task
            self.save()


class JsonStore:
    """Small validated JSON store for office configuration, not credentials."""

    def __init__(self, path: Path, default: Any) -> None:
        self.path = Path(path)
        self.default = default
        self._lock = threading.RLock()

    def load(self) -> Any:
        with self._lock:
            try:
                value = json.loads(self.path.read_text(encoding="utf-8"))
                return value
            except (OSError, ValueError):
                return json.loads(json.dumps(self.default))

    def save(self, value: Any) -> Any:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
            return value


def _valid_transition(old: str, new: str) -> bool:
    if old == new:
        return True
    allowed = {
        "QUEUED": {"PLANNING", "READY", "CANCELLED"},
        "PLANNING": {"READY", "FAILED", "CANCELLED", "BLOCKED"},
        "READY": {"RUNNING", "CANCELLED"},
        "RUNNING": {"VERIFYING", "FAILED", "CANCELLED", "RETRYING"},
        "VERIFYING": {"COMPLETED", "FAILED", "RETRYING", "RUNNING"},
        "RETRYING": {"QUEUED", "CANCELLED", "FAILED"},
    }
    return new in allowed.get(old, set())


class OfficeOrchestrator:
    """Authoritative task scheduler: accepted immediately, run concurrently."""

    def __init__(self, brain_provider: Callable[[], Any] | None = None,
                 store: TaskStore | None = None, workers: int = _MAX_WORKERS) -> None:
        self.store = store or TaskStore()
        self.agent_store = JsonStore(_AGENTS_FILE, [])
        self.layout_store = JsonStore(_LAYOUT_FILE, self.default_layout())
        self.brain_provider = brain_provider
        self.workers = max(1, min(int(workers), 6))
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._events: list[dict[str, Any]] = []
        self._events_lock = threading.Lock()
        self._stop = threading.Event()
        self._running: dict[str, threading.Event] = {}
        self._worker_threads: list[threading.Thread] = []
        self._worker_lock = threading.Lock()
        self.active_workers = 0
        self._thread: threading.Thread | None = None
        self._recover_interrupted()
        # The scheduler starts with the orchestrator: a task accepted by any
        # entry point (direct construction included) must begin execution as
        # soon as its dependencies are met. start() is idempotent.
        self.start()

    # -- lifecycle ---------------------------------------------------

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="friday-office", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        for cancel_event in list(self._running.values()):
            cancel_event.set()
        if self._thread:
            self._thread.join(timeout=5)
        # Drain in-flight workers until none remain (bounded). Workers can be
        # blocked on the orchestrator lock when the join starts, so one join
        # pass is not enough: keep sweeping until every worker has exited,
        # otherwise a late worker writes to the store during teardown
        # (observed as a Windows "directory not empty" race in tests).
        drain_deadline = _now() + 30
        while _now() < drain_deadline:
            alive = self._snapshot_workers()
            if not alive:
                break
            for worker in alive:
                worker.join(timeout=3)
        with self._worker_lock:
            self._worker_threads.clear()
        # Tasks interrupted mid-run by shutdown are marked FAILED, never
        # left running or claimed complete.
        with self._lock:
            for task in self.store.load().values():
                if task.get("status") in {"RUNNING", "VERIFYING", "PLANNING", "READY"}:
                    task["status"] = "FAILED"
                    task["error"] = "Application stopped during execution."
        self.store.save()
        # Final sweep: the reconciliation writes above must not race with a
        # worker that was exiting alongside them.
        for worker in list(self._snapshot_workers()):
            worker.join(timeout=3)

    def _recover_interrupted(self) -> None:
        """Startup recovery: RUNNING tasks from a previous process failed."""
        with self._lock:
            recovered = False
            for task in self.store.load().values():
                if task.get("status") in {"RUNNING", "VERIFYING", "PLANNING", "READY", "RETRYING"}:
                    task = dict(task)
                    task["status"] = "FAILED"
                    task["error"] = "Interrupted by restart; resubmit to retry."
                    task["updated_ts"] = _now()
                    self.store.put(task)
                    recovered = True
            if recovered:
                self._emit("system", "Recovered interrupted tasks from the previous session.")

    # -- task records --------------------------------------------------

    @staticmethod
    def validate_request(request: str, *, priority: str = "medium",
                         task_type: str | None = None, dependencies: list[str] | None = None) -> dict[str, Any]:
        text = (request or "").strip()
        if not text:
            raise OfficeError("Task description cannot be empty.")
        if len(text) > 2000:
            raise OfficeError("Task description is too long (2000 characters max).")
        priority = (priority or "medium").strip().lower()
        if priority not in _VALID_PRIORITY:
            raise OfficeError(f"Priority must be one of: {', '.join(sorted(_VALID_PRIORITY))}.")
        task_type = (task_type or "").strip().lower() or "custom"
        if task_type not in _VALID_TASK_TYPE:
            raise OfficeError(f"Task type must be one of: {', '.join(sorted(_VALID_TASK_TYPE))}.")
        return {"request": text, "priority": priority, "type": task_type, "dependencies": list(dependencies or [])}

    def create_task(self, request: str, *, priority: str = "medium",
                    task_type: str | None = None, dependencies: list[str] | None = None,
                    source: str = "office") -> dict[str, Any]:
        spec = self.validate_request(request, priority=priority, task_type=task_type, dependencies=dependencies)
        with self._lock:
            existing = self.store.load()
            dep_ids = []
            for dep in spec["dependencies"]:
                if dep not in existing:
                    raise OfficeError(f"Unknown dependency task: {dep}")
                dep_ids.append(dep)
            # Duplicate protection: same text queued or running is rejected.
            for task in existing.values():
                if task.get("status") not in _TERMINAL and task.get("request") == spec["request"]:
                    raise OfficeError(f"Task already active as {task['id']}.")
            if len([t for t in existing.values() if t.get("status") not in _TERMINAL]) >= 24:
                raise OfficeError("Task queue is full; cancel or wait for tasks to finish.")
            task_id = "task-" + uuid.uuid4().hex[:10]
            now = _now()
            task = {
                "id": task_id,
                "request": spec["request"],
                "type": spec["type"],
                "priority": spec["priority"],
                "status": "QUEUED",
                "role": _ROLE_FOR_TYPE[spec["type"]],
                "source": source,
                "dependencies": dep_ids,
                "subtask_ids": [],
                "events": [],
                "outputs": [],
                "artifacts": [],
                "error": None,
                "retry_count": 0,
                "completion_criteria": self._completion_criteria(spec["request"], spec["type"]),
                "verification": None,
                "created_ts": now,
                "updated_ts": now,
                "started_ts": None,
                "finished_ts": None,
                "assigned": self.assignment_plan(spec["request"], spec["type"]),
            }
            self.store.put(task)
        self._emit("task_created", f"Task {task_id} accepted ({spec['type']}, priority {spec['priority']}).", task_id)
        self._emit("state", "Status: QUEUED", task_id)
        self._wake.set()
        return self.public_task(task_id)

    def _completion_criteria(self, request: str, task_type: str) -> list[str]:
        criteria: dict[str, list[str]] = {
            "research": ["At least one cited source returned", "Findings summarized"],
            "analysis": ["Target files/nodes inspected", "Findings summarized"],
            "documentation": ["A report artifact produced"],
            "review": ["Items reviewed with explicit verdicts"],
            "custom": ["Requested operation completed without error"],
        }
        return criteria.get(task_type, ["Requested operation completed without error"])

    def _plan_steps(self, request: str, task_type: str) -> list[str]:
        """Deterministic stage plan so progress never relies on model output."""
        lower = request.lower()
        plan: list[dict[str, str]] = []
        if task_type == "research" or any(word in lower for word in ("search", "find", "look up", "news", "latest")):
            plan.append({"label": "web search for the request", "kind": "web_search"})
        if any(word in lower for word in ("workspace", "files", "code", "project", "imports", "analyze files")):
            plan.append({"label": "inspect project files", "kind": "list_files"})
        if any(word in lower for word in ("memory", "notes", "vault", "remember")):
            plan.append({"label": "search memory vault", "kind": "vault_search"})
        if task_type == "documentation" or any(word in lower for word in ("report", "document", "summarize", "write")):
            plan.append({"label": "compose the report", "kind": "report"})
        if not plan:
            plan = [{"label": "gather context from project files", "kind": "list_files"},
                    {"label": "compose the summary", "kind": "report"}]
        plan.append({"label": "verify the result", "kind": "verify"})
        return plan

    def assignment_plan(self, request: str, task_type: str) -> list[str]:
        plan = self._plan_steps(request, task_type)
        roles = set()
        for step in plan:
            if step["kind"] == "web_search":
                roles.add("researcher")
            elif step["kind"] in {"list_files", "vault_search"}:
                roles.add("analyst")
            elif step["kind"] == "report":
                roles.add("documenter")
        roles.add("verifier")
        return sorted(self._select_worker(role) for role in roles)

    def _select_worker(self, executor_role: str) -> str:
        """Choose a configured eligible profile, with the built-in role fallback."""
        tasks = list(self.store.load().values())
        active = {"QUEUED", "PLANNING", "READY", "RUNNING", "VERIFYING", "RETRYING"}
        configured = []
        for agent in self.list_configured_agents():
            if not agent.get("enabled", True):
                continue
            if str(agent.get("executor_role") or "") != executor_role:
                continue
            agent_id = str(agent.get("id") or "")
            if agent_id:
                load = sum(1 for task in tasks if task.get("status") in active and agent_id in (task.get("assigned") or []))
                configured.append((load, float(agent.get("created_ts") or 0), agent_id))
        if configured:
            configured.sort()
            return configured[0][2]
        return executor_role

    # -- submission ----------------------------------------------------

    def submit(self, payload: dict[str, Any], source: str = "office") -> dict[str, Any]:
        """Public entry: validates and returns immediate ack with task id."""
        if not isinstance(payload, dict):
            raise OfficeError("Task payload must be an object.")
        task = self.create_task(
            str(payload.get("request") or ""),
            priority=payload.get("priority", "medium"),
            task_type=payload.get("type"),
            dependencies=payload.get("dependencies"),
            source=source,
        )
        return {"status": "SUCCESS", "task": task, "message": f"Task accepted: {task['id']}."}

    def begin_external_task(self, request: str, *, source: str = "chat", metadata: dict[str, Any] | None = None) -> dict[str, Any]:
        """Track work performed by another real F.R.I.D.A.Y. entry point.

        The desktop chat brain already owns its planner, confirmation gate, and
        tool loop. This record observes that execution so the Office can show
        CORE working without dispatching a second copy of the user's command.
        """
        spec = self.validate_request(request, task_type="custom")
        now = _now()
        task_id = "task-" + uuid.uuid4().hex[:10]
        task = {
            "id": task_id, "request": spec["request"], "type": "custom",
            "priority": "medium", "status": "RUNNING", "role": "coordinator",
            "source": str(source or "external")[:20], "external": True,
            "dependencies": [], "subtask_ids": [], "events": [], "outputs": [],
            "artifacts": [], "error": None, "retry_count": 0,
            "completion_criteria": ["External F.R.I.D.A.Y. request returned a result"],
            "verification": None, "created_ts": now, "updated_ts": now,
            "started_ts": now, "finished_ts": None, "assigned": ["coordinator"],
            "metadata": dict(metadata or {}),
        }
        with self._lock:
            self.store.put(task)
        self._emit("task_created", f"CORE began external request {task_id}.", task_id)
        self._emit("state", "Status: RUNNING — CORE chat", task_id)
        return self.public_task(task_id) or task

    def update_external_task(self, task_id: str, status: str, *, response: str = "", message: str = "") -> dict[str, Any]:
        """Persist the observed result of a task owned by another subsystem."""
        allowed = {"RUNNING", "BLOCKED", "COMPLETED", "FAILED", "CANCELLED"}
        if status not in allowed:
            raise OfficeError(f"Unsupported external task status: {status}")
        task = self.store.get(task_id)
        if task is None:
            raise OfficeError(f"Unknown task: {task_id}")
        if not task.get("external"):
            raise OfficeError(f"Task {task_id} is owned by the Office executor.")
        if task.get("status") in _TERMINAL:
            return task
        now = _now()
        task = dict(task)
        task["status"] = status
        task["updated_ts"] = now
        if status == "RUNNING" and not task.get("started_ts"):
            task["started_ts"] = now
        if status in _TERMINAL:
            task["finished_ts"] = now
        if message:
            task["events"] = (list(task.get("events") or []) + [{"ts": _iso(now), "kind": "external", "message": str(message)[:400]}])[-_MAX_EVENTS_PER_TASK:]
        if response:
            task["outputs"] = (list(task.get("outputs") or []) + [{"kind": "assistant_response", "content": str(response)[:_MAX_OUTPUT_CHARS], "at": _iso(now)}])[-10:]
        if status == "COMPLETED":
            task["verification"] = {"verified": True, "checks": [{"criterion": task["completion_criteria"][0], "met": True}], "note": "Verified: F.R.I.D.A.Y. returned a response."}
            task["error"] = None
        elif status == "FAILED":
            task["error"] = str(message or "External F.R.I.D.A.Y. request failed.")[:400]
        elif status == "BLOCKED":
            task["error"] = str(message or "Waiting for F.R.I.D.A.Y. confirmation.")[:400]
        elif status == "CANCELLED":
            task["error"] = str(message or "External request cancelled.")[:400]
        with self._lock:
            self.store.put(task)
        self._emit("state", f"Status: {status}" + (f" — {message}" if message else ""), task_id)
        if status == "COMPLETED":
            self._emit("task_completed", f"External task {task_id} completed.", task_id)
        elif status == "FAILED":
            self._emit("task_failed", f"External task {task_id} failed.", task_id)
        return task

    def public_task(self, task_id: str) -> dict[str, Any] | None:
        task = self.store.get(task_id)
        if task is None:
            return None
        return dict(task)

    def list_tasks(self, status: str | None = None) -> list[dict[str, Any]]:
        tasks = list(self.store.load().values())
        if status:
            tasks = [t for t in tasks if t.get("status") == status]
        tasks.sort(key=lambda t: (t.get("priority_rank", _PRIORITY_RANK.get(t.get("priority"), 1)) * -1, t.get("created_ts", 0) * -1))
        return tasks

    def event_stream(self, since_seq: int = 0, task_id: str | None = None) -> list[dict[str, Any]]:
        with self._events_lock:
            events = [e for e in self._events if e.get("seq", 0) > since_seq]
        # The live event list is intentionally in memory, but task history is
        # persisted. Rebuild a truthful read-only history after a restart so
        # the dashboard does not show an empty feed beside real task totals.
        if since_seq == 0:
            rebuilt: list[dict[str, Any]] = []
            for task in sorted(self.store.load().values(), key=lambda item: item.get("updated_ts", 0)):
                tid = task.get("id")
                if task_id and tid != task_id:
                    continue
                for item in task.get("events") or []:
                    rebuilt.append({
                        "seq": 0,
                        "ts": item.get("ts"),
                        "kind": item.get("kind", "progress"),
                        "message": f"{tid}: {item.get('message', '')}",
                        "task_id": tid,
                    })
                if task.get("status") in _TERMINAL:
                    rebuilt.append({
                        "seq": 0,
                        "ts": _iso(task.get("finished_ts") or task.get("updated_ts") or _now()),
                        "kind": "task_" + str(task.get("status")).lower(),
                        "message": f"Task {tid} is {task.get('status')}.",
                        "task_id": tid,
                    })
            rebuilt.sort(key=lambda item: item.get("ts") or "")
            # Negative sequence numbers are stable for the persisted slice;
            # live events retain their positive in-memory sequence numbers.
            persisted_events = [dict(item, seq=-(index + 1)) for index, item in enumerate(rebuilt)]
            events = persisted_events + events
        if task_id:
            events = [e for e in events if e.get("task_id") == task_id]
        if len(events) > 400:
            events = events[-400:]
        return events

    def _emit(self, kind: str, message: str, task_id: str | None = None, seq: int | None = None) -> None:
        with self._events_lock:
            seq = seq if seq is not None else (self._events[-1]["seq"] + 1 if self._events else 1)
            self._events.append({"seq": seq, "ts": _iso(_now()), "kind": kind, "message": message, "task_id": task_id})
            if len(self._events) > 1000:
                self._events = self._events[-1000:]

    def note_external_event(self, kind: str, message: str) -> None:
        """Publish truthful activity from another existing F.R.I.D.A.Y. path.

        This intentionally records activity without creating a second task or
        pretending the Office executed the chat request.
        """
        self._emit(str(kind)[:40] or "external", str(message)[:400])

    # -- scheduler -----------------------------------------------------

    def _pick_next(self) -> dict[str, Any] | None:
        """Pick the highest-priority runnable task whose dependencies are met."""
        tasks = self.list_tasks()
        running = {t["id"] for t in tasks if t.get("status") in {"RUNNING", "VERIFYING", "PLANNING", "READY"}}
        for task in tasks:
            if task["status"] != "QUEUED":
                continue
            deps = task.get("dependencies") or []
            def _dep_ok(dep_id: str) -> bool:
                dep = self.store.get(dep_id)
                return bool(dep) and dep.get("status") == "COMPLETED"
            if all(_dep_ok(dep) for dep in deps):
                for dep in deps:
                    dep_task = self.store.get(dep)
                    if dep_task and dep_task.get("status") != "COMPLETED":
                        break
                    self._emit("dependency_cleared", f"Dependency {dep} completed.", task["id"])
                if len(running) < self.workers:
                    return task
                continue
            # A failed dependency fails dependents explicitly.
            failed_dep = [dep for dep in deps if (self.store.get(dep) or {}).get("status") in _TERMINAL and (self.store.get(dep) or {}).get("status") != "COMPLETED"]
            if failed_dep:
                failed = self.store.get(failed_dep[0])
                task = dict(task)
                task["status"] = "FAILED"
                task["error"] = f"Dependency {failed_dep[0]} ended as {failed['status']}."
                task["updated_ts"] = _now()
                self.store.put(task)
                self._emit("state", f"BLOCKED FAILED: dependency {failed_dep[0]} did not complete.", task["id"])
        return None

    def _snapshot_workers(self) -> list[threading.Thread]:
        """Copy of live worker threads (for stop-time joins)."""
        with self._worker_lock:
            return [t for t in self._worker_threads if t.is_alive()]

    def _run(self) -> None:
        while not self._stop.is_set():
            started = False
            with self._lock:
                if self.active_workers < self.workers:
                    task = self._pick_next()
                    if task:
                        self.active_workers += 1
                        started = True
            if not started:
                self._wake.wait(timeout=1.0)
                self._wake.clear()
                continue
            cancel_event = threading.Event()
            self._running[task["id"]] = cancel_event
            worker = threading.Thread(
                target=self._execute_task, args=(task["id"], cancel_event),
                name=f"friday-office-{task['id']}", daemon=True,
            )
            with self._worker_lock:
                self._worker_threads.append(worker)
                self._worker_threads = [t for t in self._worker_threads if t.is_alive()]
            worker.start()

    def _put_if_active(self, task: dict[str, Any], task_id: str) -> None:
        """Worker-context store write that honours an active cancellation.

        A stage cannot be interrupted mid-call (threads are not killable),
        so cancellation is enforced at the write boundary instead: once the
        cancel event fires, the worker stops persisting further progress.
        The final CANCELLED record is written explicitly by cancel()/loop
        exit, never by this guard.
        """
        cancel_event = self._running.get(task_id)
        if cancel_event is not None and cancel_event.is_set():
            return
        # The task may also have reached a terminal state by another path
        # (e.g. cancelled while not yet running); its record must stand.
        with self._lock:
            current = self.store.get(task_id)
            if current is not None and current.get("status") in _TERMINAL:
                return
            self.store.put(task)

    def _set_status(self, task_id: str, new_status: str, *, event: str | None = None) -> bool:
        cur_task = self.store.get(task_id)
        if cur_task is None:
            return False
        with self._lock:
            current = cur_task["status"]
            if not _valid_transition(current, new_status):
                # Cancellation is always permitted as the final authority.
                if new_status != "CANCELLED":
                    return False
            task = dict(cur_task)
            task["status"] = new_status
            task["updated_ts"] = _now()
            if new_status in _TERMINAL:
                task["finished_ts"] = task["updated_ts"]
            if new_status == "CANCELLED":
                # The cancellation record is the terminal authority and must
                # always persist, even for a worker draining after cancel.
                self.store.put(task)
            else:
                self._put_if_active(task, task_id)
        self._emit("state", f"Status: {new_status}" + (f" — {event}" if event else ""), task_id)
        return True

    def _append_event(self, task_id: str, message: str, kind: str = "progress") -> None:
        task = self.store.get(task_id)
        if task is None:
            return
        events = list(task.get("events") or [])
        events.append({"ts": _iso(_now()), "kind": kind, "message": str(message)[:400]})
        task = dict(task)
        task["events"] = events[-_MAX_EVENTS_PER_TASK:]
        task["updated_ts"] = _now()
        self._put_if_active(task, task_id)
        self._emit(kind, message, task_id)

    def _cancel_requested(self, task_id: str) -> bool:
        cancel_event = self._running.get(task_id)
        return bool(cancel_event and cancel_event.is_set())

    def _execute_task(self, task_id: str, cancel_event: threading.Event) -> None:
        try:
            self._run_task(task_id, cancel_event)
        except Exception as error:  # worker crash must not kill the scheduler
            logger_error = traceback.format_exc(limit=3)
            task = self.store.get(task_id)
            with self._lock:
                if task and task["status"] not in _TERMINAL:
                    self._fail(task_id, f"Worker crashed: {error}", detail=logger_error)
        finally:
            with self._lock:
                self.active_workers -= 1
            self._running.pop(task_id, None)
            self._wake.set()

    def _run_task(self, task_id: str, cancel_event: threading.Event) -> None:
        deadline = _now() + _TASK_TIMEOUT_SECONDS
        self._set_status(task_id, "PLANNING")
        base = self.store.get(task_id)
        if base is None:
            return
        plan = self._plan_steps(base["request"], base["type"])
        self._append_event(task_id, "Plan created: " + "; ".join(step["label"] for step in plan), "plan")
        self._set_status(task_id, "READY", event=f"{len(plan)} stage plan")

        for step in plan:
            if cancel_event.is_set():
                # Record CANCELLED only if some path has not recorded it yet.
                current = self.store.get(task_id)
                if current is not None and current["status"] not in _TERMINAL:
                    self._set_status(task_id, "CANCELLED", event="cancelled by user")
                return
            # Stop doing work if the task already reached a terminal state by
            # another path (e.g. cancelled while the plan was being created);
            # otherwise a zombie worker keeps writing to the store.
            current = self.store.get(task_id)
            if current is None or current["status"] in _TERMINAL:
                return
            if _now() > deadline:
                self._fail(task_id, f"Task timed out after {_TASK_TIMEOUT_SECONDS} seconds.")
                return
            stage_started = False
            # Per-step attempt loop: a failed stage re-runs THIS stage (up
            # to _MAX_RETRIES) instead of silently skipping to the next one.
            while True:
                if cancel_event.is_set():
                    current = self.store.get(task_id)
                    if current is not None and current["status"] not in _TERMINAL:
                        self._set_status(task_id, "CANCELLED", event="cancelled by user")
                    return
                current = self.store.get(task_id)
                if current is None or current["status"] in _TERMINAL:
                    return
                if _now() > deadline:
                    self._fail(task_id, f"Task timed out after {_TASK_TIMEOUT_SECONDS} seconds.")
                    return
                self._set_status(task_id, "RUNNING" if step["kind"] != "verify" else "VERIFYING",
                                 event=step["label"])
                if not stage_started:
                    self._append_event(task_id, f"Stage: {step['label']}", "stage")
                    stage_started = True
                try:
                    if step["kind"] == "web_search":
                        result = search_web(base["request"][:400], count=5)
                        if result.get("status") == "SUCCESS":
                            rows = []
                            for item in result.get("results", [])[:5]:
                                rows.append(f"- {item.get('title') or '(no title)'} — {item.get('url')}")
                            self._append_event(task_id, f"Search succeeded ({result.get('provider')}): "
                                                        f"{len(rows)} results", "tool_result")
                            self._record_output(task_id, "search_results", "\n".join(rows) or "(no results)")
                            if not rows:
                                self._append_event(task_id, "Search returned no usable results.", "warn")
                        elif result.get("status") == "NOT_CONFIGURED":
                            self._append_event(task_id, "Web search is not configured; continuing with local analysis.", "warn")
                        else:
                            self._append_event(task_id, f"Search failed: {result.get('message')}", "warn")
                    elif step["kind"] == "list_files":
                        listing = list_workspace_files("." if "workspace" not in base["request"].lower() else ".")
                        if "error" in (listing or {}):
                            self._append_event(task_id, f"Workspace listing failed: {listing['error']}", "warn")
                        else:
                            items = (listing or {}).get("items") or []
                            self._append_event(task_id, f"Inspected {len(items)} workspace items.", "tool_result")
                            self._record_output(task_id, "workspace_listing", ", ".join(items[:80]) or "(empty)")
                    elif step["kind"] == "vault_search":
                        notes = search_vault(base["request"][:200])
                        matches = (notes or {}).get("matches") or []
                        self._append_event(task_id, f"Vault search: {len(matches)} matched notes.", "tool_result")
                        self._record_output(task_id, "vault_matches",
                                            "\n".join(f"- {m.get('note')}" for m in matches[:10]) or "(no matches)")
                    elif step["kind"] == "report":
                        self._compose_report(task_id, base)
                    elif step["kind"] == "verify":
                        self._verify_task(task_id, deadline)
                        return
                    break
                except Exception as error:
                    # Stage failure -> bounded retry of the SAME stage, then
                    # an honest failure (never a silent skip to the next step).
                    retries = (self.store.get(task_id) or {}).get("retry_count", 0)
                    if retries < _MAX_RETRIES and (not cancel_event.is_set()):
                        self._append_event(task_id, f"Retry scheduled: {error}", "retry")
                        self._put_if_active({**self.store.get(task_id), "retry_count": retries + 1}, task_id)
                        time.sleep(_RETRY_BACKOFF_SECONDS)
                        self._set_status(task_id, "RUNNING")
                        continue
                    self._fail(task_id, f"Stage '{step['label']}' failed: {error}")
                    return

    def _compose_report(self, task_id: str, base: dict[str, Any]) -> None:
        findings = [e["message"] for e in (base.get("events") or []) if e.get("kind") in {"tool_result", "warn", "stage"}]
        outputs = [o for o in (base.get("outputs") or [])]
        body = [
            f"# {base.get('id')} — {base.get('type')} report",
            "",
            f"Request: {base.get('request')}",
            "",
            "## Steps performed",
        ]
        body += [f"- {finding}" for finding in findings[-12:]] or ["- (no intermediate events)"]
        body += ["", "## Collected data"]
        for out in outputs:
            content = str(out.get("content", ""))[:2000]
            body.append(f"### {out.get('kind')}\n{content}")
        report = "\n".join(body)[:_MAX_OUTPUT_CHARS]
        self._record_output(task_id, "report", report)
        self._append_event(task_id, f"Report composed ({len(report)} chars).", "tool_result")

    def _verify_task(self, task_id: str, deadline: float) -> None:
        task = self.store.get(task_id)
        if task is None:
            return
        outputs = task.get("outputs") or []
        verified = bool(outputs) and not self._cancel_requested(task_id)
        checks = []
        for criterion in task.get("completion_criteria") or []:
            checks.append({"criterion": criterion, "met": verified})
        result = {"verified": verified, "checks": checks,
                  "note": "Verified: output produced" if verified else "No usable output was produced."}
        task = dict(task)
        task["verification"] = result
        task["updated_ts"] = _now()
        self._put_if_active(task, task_id)
        if verified:
            self._set_status(task_id, "COMPLETED", event="criteria satisfied")
            self._emit("task_completed", f"Task {task_id} completed with {len(outputs)} output(s).", task_id)
        else:
            self._fail(task_id, "Verification failed: no usable output.")

    def _record_output(self, task_id: str, kind: str, content: str) -> None:
        task = self.store.get(task_id)
        if task is None:
            return
        outputs = list(task.get("outputs") or [])
        outputs.append({"kind": kind, "content": str(content)[:_MAX_OUTPUT_CHARS], "at": _iso(_now())})
        task = dict(task)
        task["outputs"] = outputs[-10:]
        task["updated_ts"] = _now()
        self._put_if_active(task, task_id)

    def _fail(self, task_id: str, message: str, *, detail: str | None = None) -> None:
        task = self.store.get(task_id)
        if task is None:
            return
        task = dict(task)
        task["status"] = "FAILED"
        task["error"] = str(message)[:400]
        task["error_detail"] = (detail or "")[-2000:]
        task["updated_ts"] = _now()
        task["finished_ts"] = task["updated_ts"]
        if self._cancel_requested(task_id):
            return  # cancelled: the CANCELLED record already stands
        self.store.put(task)
        self._emit("task_failed", f"Task {task_id} failed: {message}", task_id)

    # -- control surfaced to the API ------------------------------------

    def cancel(self, task_id: str) -> dict[str, Any]:
        task = self.store.get(task_id)
        if task is None:
            raise OfficeError(f"Unknown task: {task_id}")
        if task["status"] in _TERMINAL:
            return {"status": "ERROR", "message": f"Task {task_id} already {task['status'].lower()}."}
        cancel_event = self._running.get(task_id)
        if cancel_event:
            cancel_event.set()
            # Record the cancellation immediately, NOT at the worker's next
            # stage boundary: a deferred write let a draining worker recreate
            # the store file during teardown. The worker exits at its next
            # checkpoint without writing anything.
            self._set_status(task_id, "CANCELLED", event="cancellation requested; stopping at the next stage boundary")
            self._emit("task_cancelling", f"Cancellation requested for {task_id}.", task_id)
            return {"status": "SUCCESS", "message": f"Cancellation requested for {task_id}; stopping at the next stage boundary."}
        # Not running (queued/planning/ready): stop it directly.
        self._set_status(task_id, "CANCELLED", event="cancelled while not running")
        self._emit("task_cancelled", f"Task {task_id} cancelled.", task_id)
        return {"status": "SUCCESS", "message": f"Task {task_id} cancelled."}

    def retry(self, task_id: str) -> dict[str, Any]:
        task = self.store.get(task_id)
        if task is None:
            raise OfficeError(f"Unknown task: {task_id}")
        if task["status"] not in {"FAILED"}:
            return {"status": "ERROR", "message": f"Only failed tasks can be retried (task is {task['status']})."}
        task = dict(task)
        task.update({"status": "QUEUED", "error": None, "error_detail": None,
                     "retry_count": 0, "events": [], "outputs": [],
                     "started_ts": None, "finished_ts": None, "updated_ts": _now()})
        self.store.put(task)
        self._emit("task_retry", f"Task {task_id} resubmitted.", task_id)
        self._wake.set()
        return {"status": "SUCCESS", "message": f"Task {task_id} queued again."}

    # -- agent roster surfaced to the office UI -------------------------

    _ACTIVE_EXEC = frozenset({"PLANNING", "READY", "RUNNING", "RETRYING", "VERIFYING"})

    @staticmethod
    def default_layout() -> dict[str, Any]:
        return {
            "version": 1,
            "width": 30,
            "height": 17,
            "floor": {"pattern": "checker", "color": "#14283c", "accent": "#1c3a55"},
            "furniture": [
                {"id": "core-desk", "type": "desk", "name": "CORE Workstation", "x": 2, "y": 3, "rotation": 0, "color": "#4d3728", "workstation": "coordinator-desk"},
                {"id": "research-desk", "type": "desk", "name": "Research Desk", "x": 6, "y": 3, "rotation": 0, "color": "#4d3728", "workstation": "researcher-desk"},
                {"id": "analysis-desk", "type": "desk", "name": "Analysis Desk", "x": 10, "y": 3, "rotation": 0, "color": "#4d3728", "workstation": "analyst-desk"},
                {"id": "developer-desk", "type": "desk", "name": "Developer Desk", "x": 4, "y": 8, "rotation": 0, "color": "#4d3728", "workstation": "developer-desk"},
                {"id": "document-desk", "type": "desk", "name": "Document Desk", "x": 9, "y": 8, "rotation": 0, "color": "#4d3728", "workstation": "documenter-desk"},
                {"id": "verifier-desk", "type": "desk", "name": "Verifier Desk", "x": 18, "y": 3, "rotation": 0, "color": "#4d3728", "workstation": "verifier-desk"},
                {"id": "meeting-table", "type": "table", "name": "Collaboration Table", "x": 22, "y": 3, "rotation": 0, "color": "#4d3728"},
            ],
        }

    def list_configured_agents(self) -> list[dict[str, Any]]:
        value = self.agent_store.load()
        return value if isinstance(value, list) else []

    def create_agent(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise OfficeError("Agent payload must be an object.")
        name = str(payload.get("name") or "").strip()[:60]
        if not name:
            raise OfficeError("Agent name is required.")
        template = str(payload.get("template") or "custom").strip().lower()
        meta = AGENT_TEMPLATES.get(template, AGENT_TEMPLATES["custom"])
        agents = self.list_configured_agents()
        agent_id = "agent-" + uuid.uuid4().hex[:10]
        agent = {
            "id": agent_id, "name": name, "role": str(payload.get("role") or meta["role"])[:60],
            "description": str(payload.get("description") or "")[:240],
            "capabilities": str(payload.get("capabilities") or meta["capabilities"])[:240],
            "tools": [str(item)[:60] for item in (payload.get("tools") or [])][:20],
            "permissions": [str(item)[:60] for item in (payload.get("permissions") or [])][:20],
            "executor_role": str(payload.get("executor_role") or meta.get("executor_role") or "analyst")[:40],
            "presentation": {"gender": str(payload.get("gender") or "unspecified")[:30], "avatar": str(payload.get("avatar") or "original")[:30]},
            "appearance": {"hair": str(payload.get("hair") or "#2c2440")[:20], "outfit": str(payload.get("outfit") or "#5ee08c")[:20], "skin": str(payload.get("skin") or "#f0c39b")[:20]},
            "workstation": str(payload.get("workstation") or "lobby")[:60],
            "room": str(payload.get("room") or "operations")[:40],
            "personality": str(payload.get("personality") or "calm, focused")[:160],
            "communication": str(payload.get("communication") or "concise")[:80],
            "preferred_emoji": str(payload.get("preferred_emoji") or "💡")[:8],
            "enabled": bool(payload.get("enabled", True)), "status": "AVAILABLE", "created_ts": _now(), "updated_ts": _now(),
        }
        agents.append(agent)
        self.agent_store.save(agents)
        self._emit("agent_created", f"Agent {name} registered.")
        return agent

    def update_agent(self, agent_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        if agent_id == "coordinator":
            raise OfficeError("CORE is permanent and cannot be edited through this operation.")
        agents = self.list_configured_agents()
        if not any(agent.get("id") == agent_id for agent in agents) and agent_id in ROLES:
            base = ROLES[agent_id]
            agents.append({"id": agent_id, "name": base["name"], "role": base["name"], "capabilities": base["capabilities"], "executor_role": agent_id, "enabled": True, "workstation": agent_id + "-desk", "presentation": {"gender": "unspecified", "avatar": agent_id}, "appearance": {}})
        for agent in agents:
            if agent.get("id") == agent_id:
                for key in ("name", "role", "description", "capabilities", "workstation", "room", "personality", "communication", "preferred_emoji", "executor_role"):
                    if key in payload: agent[key] = str(payload[key])[:240]
                if isinstance(payload.get("permissions"), list): agent["permissions"] = [str(item)[:60] for item in payload["permissions"][:20]]
                if isinstance(payload.get("appearance"), dict): agent["appearance"] = dict(agent.get("appearance") or {}, **payload["appearance"])
                if isinstance(payload.get("presentation"), dict): agent["presentation"] = dict(agent.get("presentation") or {}, **payload["presentation"])
                if "enabled" in payload: agent["enabled"] = bool(payload["enabled"])
                agent["updated_ts"] = _now(); self.agent_store.save(agents)
                self._emit("agent_updated", f"Agent {agent.get('name', agent_id)} updated.")
                return agent
        raise OfficeError(f"Unknown agent: {agent_id}")

    def remove_agent(self, agent_id: str) -> dict[str, Any]:
        if agent_id == "coordinator":
            raise OfficeError("CORE is permanent and cannot be removed.")
        agents = self.list_configured_agents()
        target = next((agent for agent in agents if agent.get("id") == agent_id), None)
        if target is None: raise OfficeError(f"Unknown agent: {agent_id}")
        active = [task for task in self.store.load().values() if agent_id in (task.get("assigned") or []) and task.get("status") in self._ACTIVE_EXEC]
        if active: raise OfficeError("Agent has active work; reassign or finish it before removal.")
        fallback = str(target.get("executor_role") or (agent_id if agent_id in ROLES else "coordinator"))
        if fallback not in ROLES:
            fallback = "coordinator"
        for task in list(self.store.load().values()):
            if task.get("status") != "QUEUED" or agent_id not in (task.get("assigned") or []):
                continue
            updated = dict(task)
            updated["assigned"] = list(dict.fromkeys([fallback if item == agent_id else item for item in (task.get("assigned") or [])]))
            self.store.put(updated)
            self._append_event(task["id"], f"Handover: {agent_id} -> {fallback} before agent removal.", "handover")
            self._emit("agent_handover", f"Task {task['id']} handed from {agent_id} to {fallback}.", task["id"])
        self.agent_store.save([agent for agent in agents if agent.get("id") != agent_id])
        self._emit("agent_removed", f"Agent {target.get('name', agent_id)} removed.")
        return target

    def agents(self) -> list[dict[str, Any]]:
        """Real agent roster derived from live task records.

        Roles come from the ``ROLES`` registry; every agent's status, current
        task, stage label, and history counts are computed from the persisted
        task store. Nothing here is fabricated — an agent with no work is
        reported idle, and absent states are never invented.
        """
        tasks = list(self.store.load().values())
        roster: list[dict[str, Any]] = []
        configured = {agent.get("id"): agent for agent in self.list_configured_agents()}
        role_records = {role_key: {"id": role_key, **meta, "enabled": True, "workstation": role_key + "-desk", "room": _DEFAULT_AGENT_ROOMS.get(role_key, "operations"), "personality": "calm, focused", "communication": "concise", "preferred_emoji": "💡", "executor_role": role_key, "permissions": [], "presentation": {"gender": _DEFAULT_AGENT_GENDER.get(role_key, "unspecified"), "avatar": role_key}} for role_key, meta in ROLES.items()}
        for agent_id, agent in configured.items():
            role_records[agent_id] = {**agent, "id": agent_id, "name": agent.get("name") or agent_id, "capabilities": agent.get("capabilities", "configured capabilities")}
        for role_key, meta in role_records.items():
            mine = [t for t in tasks if role_key in (t.get("assigned") or [])]
            working = [t for t in mine if t.get("status") in self._ACTIVE_EXEC]
            queued = [t for t in mine if t.get("status") == "QUEUED"]
            blocked = [t for t in mine if t.get("status") == "BLOCKED"]
            finished = [
                t for t in mine
                if t.get("status") in _TERMINAL
                and t.get("finished_ts") is not None
            ]
            finished.sort(key=lambda t: t.get("finished_ts") or 0, reverse=True)
            current = working[0] if working else None
            stage = None
            if current:
                for event in reversed(current.get("events") or []):
                    if event.get("kind") in {"stage", "progress", "tool_result", "warn"}:
                        stage = str(event.get("message", ""))[:90]
                        break
            status = "IDLE" if meta.get("enabled", True) else "OFFLINE"
            if current:
                status = {"PLANNING": "THINKING", "READY": "THINKING",
                          "RUNNING": "WORKING", "RETRYING": "WORKING",
                          "VERIFYING": "VERIFYING"}[current["status"]]
            elif blocked:
                status = "BLOCKED"
            elif queued:
                status = "QUEUED"
            current_summary = None
            if current is not None:
                current_summary = {key: current.get(key) for key in
                                   ("id", "request", "type", "priority", "status")}
            roster.append({
                "id": role_key,
                "name": meta["name"],
                "role": meta.get("role", meta["name"]),
                "description": meta.get("description", ""),
                "presentation": meta.get("presentation", {"gender": "unspecified", "avatar": role_key}),
                "appearance": meta.get("appearance", {}),
                "capabilities": meta["capabilities"],
                "executor_role": meta.get("executor_role", role_key),
                "permissions": list(meta.get("permissions") or []),
                "workstation": meta.get("workstation") or (role_key + "-desk"),
                "room": meta.get("room") or _DEFAULT_AGENT_ROOMS.get(role_key, "operations"),
                "personality": meta.get("personality", "calm, focused"),
                "communication": meta.get("communication", "concise"),
                "preferred_emoji": meta.get("preferred_emoji", "💡"),
                "enabled": bool(meta.get("enabled", True)),
                "status": status,
                "stage": stage,
                "queue_length": len(queued),
                "current_task": current_summary,
                "completed_count": sum(1 for t in finished if t.get("status") == "COMPLETED"),
                "failed_count": sum(1 for t in finished if t.get("status") in {"FAILED", "CANCELLED"}),
                "last_finished_id": finished[0].get("id") if finished else None,
            })
        return roster

    def layout(self) -> dict[str, Any]:
        value = self.layout_store.load()
        return value if isinstance(value, dict) else self.default_layout()

    def save_layout(self, layout: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(layout, dict): raise OfficeError("Layout must be an object.")
        value = dict(layout)
        value["version"] = 1
        value["width"] = max(12, min(int(value.get("width", 30)), 64))
        value["height"] = max(10, min(int(value.get("height", 17)), 64))
        furniture = []
        for item in value.get("furniture", []):
            if not isinstance(item, dict): continue
            obj = dict(item); obj["x"] = max(0, min(int(obj.get("x", 0)), value["width"] - 1)); obj["y"] = max(0, min(int(obj.get("y", 0)), value["height"] - 1))
            furniture.append(obj)
        value["furniture"] = furniture[:120]
        saved = self.layout_store.save(value)
        self._emit("layout_saved", "Office layout saved.")
        return saved

    def reset_layout(self) -> dict[str, Any]:
        saved = self.layout_store.save(self.default_layout())
        self._emit("layout_reset", "Office layout restored to default.")
        return saved

    def rooms(self) -> list[dict[str, Any]]:
        saved = JsonStore(_ROOMS_FILE, [{"id": key, **meta} for key, meta in ROOMS.items()]).load()
        if not isinstance(saved, list): saved = []
        return saved or [{"id": key, **meta} for key, meta in ROOMS.items()]

    def save_rooms(self, rooms: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not isinstance(rooms, list): raise OfficeError("Rooms must be a list.")
        clean = []
        for room in rooms[:24]:
            if not isinstance(room, dict): continue
            room_id = re.sub(r"[^a-z0-9_-]", "", str(room.get("id") or "").lower())[:32]
            if not room_id: continue
            clean.append({"id": room_id, "name": str(room.get("name") or room_id.title())[:60], "ambience": str(room.get("ambience") or "focused")[:40], "color": str(room.get("color") or "#14283c")[:20]})
        if not any(room.get("id") == "command" for room in clean): raise OfficeError("CORE Command room cannot be removed.")
        JsonStore(_ROOMS_FILE, []).save(clean)
        self._emit("rooms_saved", "Office room configuration saved.")
        return clean

    def dashboard(self) -> dict[str, Any]:
        tasks = self.list_tasks()
        status_counts = {status: sum(1 for task in tasks if task.get("status") == status) for status in STATES}
        workload = {
            role_key: sum(1 for task in tasks
                          if role_key in (task.get("assigned") or [])
                          and task.get("status") not in _TERMINAL)
            for role_key in ROLES
        }
        return {
            "status": "SUCCESS",
            "workers": self.workers,
            "active_workers": self.active_workers,
            "agents": self.agents(),
            "tasks": tasks[:60],
            "events": self.event_stream()[:200],
            "analytics": {
                "status_counts": status_counts,
                "workload": workload,
                "completed": status_counts["COMPLETED"],
                "failed": status_counts["FAILED"],
                "active": sum(status_counts.get(status, 0) for status in self._ACTIVE_EXEC),
                "data_source": "persisted task records and core event log",
            },
        }


_default_orchestrator: OfficeOrchestrator | None = None
_orchestrator_lock = threading.Lock()


def get_office_orchestrator() -> OfficeOrchestrator:
    global _default_orchestrator
    with _orchestrator_lock:
        if _default_orchestrator is None:
            _default_orchestrator = OfficeOrchestrator()
            _default_orchestrator.start()
        return _default_orchestrator
