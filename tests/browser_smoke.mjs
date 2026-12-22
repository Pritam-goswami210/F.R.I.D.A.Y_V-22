// F.R.I.D.A.Y. browser smoke test (Chrome DevTools Protocol, no dependencies).
//
// Verifies the shipped frontend through the interface a user actually uses:
//   1. CORE HUD   — boot overlay clears, Send button really submits a chat
//                   message, the response renders, HUD version syncs.
//   2. WORKSPACE  — a local command spawns a simulation; a slider interaction
//                   is echoed back by the server WITHOUT destroying the live
//                   slider element (regression guard for the slider reset /
//                   flicker bug: the old inspector rebuilt its DOM on every
//                   state echo, which dropped in-flight drag state).
//   3. OFFICE     — the page reaches the orchestrator and renders the live
//                   agent roster.
// Console errors and uncaught exceptions are collected for every page.
//
// Usage:
//   node tests/browser_smoke.mjs [baseURL] [cdpPort]
// Defaults: baseURL=http://127.0.0.1:5015  cdpPort=9333
// Requires Chrome started with --remote-debugging-port=<cdpPort>.

import http from "node:http";
import { setTimeout as sleep } from "node:timers/promises";

const BASE = process.argv[2] || "http://127.0.0.1:5015";
const CDP_PORT = Number(process.argv[3] || 9333);

function httpJson(url, method = "GET") {
    return new Promise((resolve, reject) => {
        const req = http.request(url, { method }, (res) => {
            let body = "";
            res.on("data", (chunk) => { body += chunk; });
            res.on("end", () => {
                try { resolve(JSON.parse(body)); } catch (error) { reject(new Error("bad CDP json: " + body.slice(0, 200))); }
            });
        });
        req.on("error", reject);
        req.end();
    });
}

const consoleErrors = [];
let evalSeq = 0;
const pending = new Map();

function wsSend(ws, method, params = {}) {
    const id = ++evalSeq;
    return new Promise((resolve, reject) => {
        pending.set(id, { resolve, reject });
        ws.send(JSON.stringify({ id, method, params }));
        setTimeout(() => {
            if (pending.delete(id)) reject(new Error("CDP timeout: " + method));
        }, 30000);
    });
}

async function evaluate(ws, expression, awaitPromise = false) {
    const result = await wsSend(ws, "Runtime.evaluate", { expression, awaitPromise, returnByValue: true });
    if (result.exceptionDetails) {
        throw new Error("page exception: " + JSON.stringify(result.exceptionDetails.exception || result.exceptionDetails.text));
    }
    return result.result ? result.result.value : undefined;
}

async function waitFor(ws, expression, timeoutMs = 10000, label = expression) {
    const deadline = Date.now() + timeoutMs;
    let last;
    while (Date.now() < deadline) {
        try {
            last = await evaluate(ws, expression);
            if (last) return last;
        } catch (_) { /* page may be mid-navigation */ }
        await sleep(250);
    }
    throw new Error("timeout waiting for: " + label + " (last=" + JSON.stringify(last) + ")");
}

async function navigate(ws, url) {
    await wsSend(ws, "Page.navigate", { url });
    await waitFor(ws, "document.readyState === 'complete'", 15000, "load " + url);
}

function connect(wsUrl) {
    return new Promise((resolve, reject) => {
        const ws = new WebSocket(wsUrl);
        ws.onopen = () => resolve(ws);
        ws.onerror = (error) => reject(new Error("ws error " + error.message));
        ws.onmessage = (event) => {
            const msg = JSON.parse(event.data);
            if (msg.id && pending.has(msg.id)) {
                const { resolve: res, reject: rej } = pending.get(msg.id);
                pending.delete(msg.id);
                if (msg.error) rej(new Error(msg.error.message));
                else res(msg.result);
                return;
            }
            if (msg.method === "Runtime.consoleAPICalled" && msg.params.type === "error") {
                consoleErrors.push("console.error: " + msg.params.args.map((a) => a.value ?? a.description ?? "").join(" "));
            } else if (msg.method === "Runtime.exceptionThrown") {
                const d = msg.params.exceptionDetails;
                consoleErrors.push("exception: " + (d.exception?.description || d.text));
            } else if (msg.method === "Log.entryAdded" && msg.params.entry.level === "error") {
                consoleErrors.push("log: " + msg.params.entry.text);
            }
        };
    });
}

const report = { baseURL: BASE, passed: [], failed: [] };
function check(name, ok, detail) {
    (ok ? report.passed : report.failed).push(name + (detail !== undefined ? " :: " + JSON.stringify(detail) : ""));
}

try {
    const target = await httpJson(`http://127.0.0.1:${CDP_PORT}/json/new?${encodeURIComponent(BASE + "/")}`, "PUT");
    const ws = await connect(target.webSocketDebuggerUrl);
    await wsSend(ws, "Page.enable");
    await wsSend(ws, "Runtime.enable");
    await wsSend(ws, "Log.enable");

    // ---------------------------------------------------------- 1. CORE HUD
    await waitFor(ws, "!!document.getElementById('send-btn')", 15000, "send button present");
    await waitFor(ws, "getComputedStyle(document.getElementById('credit-overlay')).visibility === 'hidden'", 15000, "boot overlay clears");
    report.bootOverlayCleared = true;

    const bubblesBefore = await evaluate(ws, "document.querySelectorAll('#chat-log .bubble').length");
    await evaluate(ws, "document.getElementById('text-input').value = 'Say hello in exactly four words.'");
    await evaluate(ws, "document.getElementById('send-btn').click()");
    // Send button must disable while in flight (duplicate-submit guard).
    await sleep(400);
    const disabledWhileSending = await evaluate(ws, "document.getElementById('send-btn').disabled === true");
    check("send button disables while request in flight", disabledWhileSending);

    await waitFor(ws, `document.querySelectorAll('#chat-log .bubble').length > ${bubblesBefore} && document.getElementById('status-text').textContent === 'SYSTEM STANDBY'`, 60000, "chat response rendered");
    const lastBubble = await evaluate(ws, "(() => { const b = document.querySelectorAll('#chat-log .bubble'); return b[b.length-1].textContent; })()");
    check("chat response rendered from backend", typeof lastBubble === "string" && lastBubble.length > 0 && !/connection error/i.test(lastBubble), lastBubble);

    const hudVersion = await evaluate(ws, "document.getElementById('tele-core').textContent");
    check("HUD version synced from /api/health", /FRIDAY_v14\./.test(hudVersion || ""), hudVersion);

    // -------------------------------------------------------- 2. WORKSPACE
    await navigate(ws, BASE + "/workspace");
    await waitFor(ws, "typeof WSCommands !== 'undefined' && typeof WSState !== 'undefined'", 15000, "workspace modules");
    await waitFor(ws, "document.getElementById('ws-boot-overlay').classList.contains('hidden')", 15000, "workspace boot overlay clears");

    const created = await evaluate(ws, `(async () => {
        const data = await WSCommands.sendText('create a mobius strip', 'text');
        return { status: data && data.status, objects: WSState.get().objects.length, selected: WSState.get().selected };
    })()`, true);
    check("workspace local command created a simulation", created && created.objects > 0, created);

    await waitFor(ws, "WSState.get().objects.length > 0 && !!WSState.get().selected", 10000, "object selected");
    await waitFor(ws, "!!document.querySelector('#ws-inspector .insp-param input[type=range]')", 10000, "inspector slider rendered");

    const sliderResult = await evaluate(ws, `(async () => {
        const input = document.querySelector('#ws-inspector .insp-param input[type=range]');
        input.__marker = 'alive';
        const step = Number(input.step) || 0.1;
        const min = Number(input.min), max = Number(input.max);
        const next = Math.min(max, Number(input.value) + step * 3);
        input.value = String(next);
        input.dispatchEvent(new Event('input', { bubbles: true }));
        await new Promise(r => setTimeout(r, 1500));   // deferred send (120ms) + response echo + refresh
        const after = document.querySelector('#ws-inspector .insp-param input[type=range]');
        const param = WSState.selectedObject() && (WSState.selectedObject().parameters || [])[0];
        const label = after && after.closest('.insp-param').querySelector('b');
        return {
            sameElement: !!(after && after.__marker === 'alive'),
            sliderValue: after ? Number(after.value) : null,
            stateValue: param ? Number(param.value) : null,
            labelValue: label ? label.textContent : null,
            paramCount: document.querySelectorAll('#ws-inspector .insp-param').length
        };
    })()`, true);
    check("slider element survives state echoes (no rebuild mid-interaction)", sliderResult.sameElement === true, sliderResult);
    check("slider value synced with backend state", sliderResult.sliderValue !== null && sliderResult.stateValue !== null && Math.abs(sliderResult.sliderValue - sliderResult.stateValue) < 1e-6, sliderResult);

    // ---------------------------------------------------------- 3. OFFICE
    await navigate(ws, BASE + "/office");
    await waitFor(ws, "(window.__officeRoster || []).length > 0", 15000, "office roster loaded");
    const officeState = await evaluate(ws, `(() => ({
        agents: (window.__officeRoster || []).length,
        conn: document.getElementById('office-connection').textContent,
        pool: document.getElementById('office-pool').textContent,
        taskCount: document.getElementById('office-task-count').textContent,
        events: (window.__officeEvents || []).length
    }))()`);
    check("office reached orchestrator and rendered live data", officeState.agents > 0 && !/OFFLINE/i.test(officeState.conn), officeState);

    await ws.close();
} catch (error) {
    report.failed.push("harness error :: " + error.message);
}

report.consoleErrors = consoleErrors;
console.log("BROWSERSMOKE:" + JSON.stringify(report, null, 2));
process.exit(report.failed.length ? 1 : 0);
