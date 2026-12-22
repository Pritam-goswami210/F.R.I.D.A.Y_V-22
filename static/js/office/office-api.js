// ---------------------------------------------------------------------------
// F.R.I.D.A.Y. OFFICE — data adapter between the real backend and the office UI.
//
// Every value consumed by the office comes from the existing orchestrator API
// (core.office via app.py). This module does not invent agent states: the
// mapping below is the documented translation from backend task/agent state
// to visual state. Anything the backend does not report is rendered as absent
// ("—"), never fabricated.
//
// Agent status mapping (OfficeOrchestrator.agents() -> visual status):
//   PLANNING/READY    -> THINKING   (agent is planning a real task)
//   RUNNING/RETRYING  -> WORKING    (agent is executing real stages)
//   VERIFYING         -> VERIFYING  (acceptance check in progress)
//   QUEUED            -> QUEUED     (task accepted, waiting for a worker slot)
//   BLOCKED           -> BLOCKED    (dependency failed; needs attention)
//   (no active tasks) -> IDLE
// ---------------------------------------------------------------------------

(function () {
    "use strict";

    const TASK_TYPES = ["research", "analysis", "documentation", "review", "custom"];
    const PRIORITIES = ["urgent", "high", "medium", "low"];
    const ACTIVE_STATUSES = ["QUEUED", "PLANNING", "READY", "RUNNING", "VERIFYING", "RETRYING", "BLOCKED"];
    const TERMINAL_BAD = ["FAILED", "CANCELLED"];

    function isAbortedMessage(payload) {
        // Flask answers JSON on errors; otherwise the core is unreachable.
        return !payload || payload.status === "ERROR";
    }

    class OfficeClient {
        constructor(baseUrl) {
            this.baseUrl = baseUrl || "";
        }

        async _fetchJson(url, options) {
            let response;
            try {
                response = await fetch(url, options);
            } catch (networkError) {
                const error = new Error("Core unreachable: " + (networkError.message || networkError));
                error.network = true;
                throw error;
            }
            let payload = null;
            try {
                payload = await response.json();
            } catch (parseError) {
                payload = null;
            }
            if (!response.ok || isAbortedMessage(payload)) {
                const message = (payload && (payload.message || payload.error)) || ("Request failed (" + response.status + ").");
                const error = new Error(message);
                error.httpStatus = response.status;
                error.payload = payload;
                throw error;
            }
            return payload;
        }

        getDashboard() { return this._fetchJson("/api/office/dashboard"); }
        getAgents() { return this._fetchJson("/api/office/agents"); }
        getEvents(sinceSeq) {
            return this._fetchJson("/api/office/events?since_seq=" + encodeURIComponent(sinceSeq || 0));
        }
        getTasks(statusFilter) {
            const suffix = statusFilter ? ("?status=" + encodeURIComponent(statusFilter)) : "";
            return this._fetchJson("/api/office/tasks" + suffix);
        }
        getTask(taskId) { return this._fetchJson("/api/office/tasks/" + encodeURIComponent(taskId)); }
        createTask(payload) {
            return this._fetchJson("/api/office/tasks", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload)
            });
        }
        cancelTask(taskId) {
            return this._fetchJson("/api/office/tasks/" + encodeURIComponent(taskId) + "/cancel", { method: "POST" });
        }
        retryTask(taskId) {
            return this._fetchJson("/api/office/tasks/" + encodeURIComponent(taskId) + "/retry", { method: "POST" });
        }
        createAgent(payload) { return this._fetchJson("/api/office/agents", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }); }
        updateAgent(id, payload) { return this._fetchJson("/api/office/agents/" + encodeURIComponent(id), { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }); }
        deleteAgent(id) { return this._fetchJson("/api/office/agents/" + encodeURIComponent(id), { method: "DELETE" }); }
        getLayout() { return this._fetchJson("/api/office/layout"); }
        saveLayout(layout) { return this._fetchJson("/api/office/layout", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(layout) }); }
        resetLayout() { return this._fetchJson("/api/office/layout/reset", { method: "POST" }); }
        getRooms() { return this._fetchJson("/api/office/rooms"); }
        saveRooms(rooms) { return this._fetchJson("/api/office/rooms", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ rooms: rooms }) }); }
        getLinks() { return this._fetchJson("/api/links"); }
        openLink(name) {
            return this._fetchJson("/api/links/open", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ name: name })
            });
        }
    }

    function statusChipClass(status) {
        switch (status) {
            case "COMPLETED": return "chip-ok";
            case "FAILED": return "chip-fail";
            case "CANCELLED": return "chip-neutral";
            case "RUNNING": case "READY": case "RETRYING": return "chip-work";
            case "PLANNING": return "chip-think";
            case "VERIFYING": return "chip-verify";
            case "BLOCKED": return "chip-blocked";
            case "QUEUED": return "chip-queued";
            default: return "chip-neutral";
        }
    }

    function agentStatusClass(status) {
        switch (status) {
            case "WORKING": return "agent-work";
            case "THINKING": return "agent-think";
            case "VERIFYING": return "agent-verify";
            case "QUEUED": return "agent-queued";
            case "BLOCKED": return "agent-blocked";
            default: return "agent-idle";
        }
    }

    function formatElapsed(startedTs, updatedTs) {
        if (!startedTs) return "—";
        const end = updatedTs || Date.now() / 1000;
        const seconds = Math.max(0, Math.round(end - startedTs));
        if (seconds < 60) return seconds + "s";
        const minutes = Math.floor(seconds / 60);
        return minutes + "m " + (seconds % 60) + "s";
    }

    function formatTs(iso) {
        if (!iso) return "—";
        return String(iso).replace("T", " ");
    }

    function escapeHtml(text) {
        const div = document.createElement("div");
        div.textContent = String(text == null ? "" : text);
        return div.innerHTML;
    }

    window.OfficeClient = OfficeClient;
    window.OfficeFormat = {
        TASK_TYPES: TASK_TYPES,
        PRIORITIES: PRIORITIES,
        ACTIVE_STATUSES: ACTIVE_STATUSES,
        TERMINAL_BAD: TERMINAL_BAD,
        statusChipClass: statusChipClass,
        agentStatusClass: agentStatusClass,
        formatElapsed: formatElapsed,
        formatTs: formatTs,
        escapeHtml: escapeHtml
    };
})();
