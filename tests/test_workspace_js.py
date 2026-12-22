"""End-to-end tests for the WORKSPACE Send pipeline: the real browser-side
JavaScript execution path, run in a Node VM with the shipped modules.

These tests exercise the actual command-handler code that the Send button and
Enter key drive in templates/workspace.html, so a silent rejection like the
original `WSCommands.wrap.hint is not a function` crash can never come back
unnoticed. Node is required (already used by the neural-network build).
"""

import json
import shutil
import unittest
from pathlib import Path

_HARNESS = r"""
const vm = require('vm');
const fs = require('fs');
const path = require('path');
const base = path.resolve('static/js/workspace');
const responses = JSON.parse(process.env.WS_FETCH_RESPONSES);

function makeCtx(responsesQueue) {
    let index = 0;
    const ctx = vm.createContext({
        window: { addEventListener: () => {}, innerWidth: 1280, innerHeight: 720, devicePixelRatio: 1 }, performance: { now: () => Date.now() },
        document: {
            readyState: 'complete',
            getElementById: () => null,
            addEventListener: () => {},
            createElement: () => ({ style: {} }),
        },
        fetch: () => {
            const spec = responsesQueue[index++] || { fail: 'no scripted response left' };
            if (spec.fail) return Promise.reject(new TypeError(spec.fail));
            return Promise.resolve({
                ok: !spec.status || spec.status === 200,
                status: spec.status || 200,
                headers: { get: () => 'application/json' },
                json: () => Promise.resolve(spec.body),
            });
        },
        AudioContext: function () {}, Audio: function () {}, URL: { createObjectURL: () => '' },
        navigator: {}, setTimeout, clearTimeout, Date, console, alert: () => {}, requestAnimationFrame: () => {},
        THREE: {
            Scene: function () { this.add = function (c) { (this.children = this.children || []).push(c); }; this.children = []; },
            PerspectiveCamera: function () { this.position = { set: () => {} }; this.aspect = 1; this.updateProjectionMatrix = () => {}; },
            WebGLRenderer: function () { this.setSize = () => {}; this.setPixelRatio = () => {}; this.render = () => {}; this.domElement = {}; },
            OrbitControls: function () { this.target = { set: () => {} }; this.update = () => {}; },
            AmbientLight: function () {}, PointLight: function () { this.position = { set: () => {} }; },
            Group: function () { this.name = ''; this.userData = {}; this.add = function (c) { (this.children = this.children || []).push(c); }; this.children = []; this.position = { set: () => {}, x: 0, y: 0, z: 0 }; },
            Mesh: function () { this.rotation = {}; this.position = { set: () => {}, x: 0, y: 0, z: 0 }; },
            PlaneGeometry: function () {}, RingGeometry: function () {}, CircleGeometry: function () {},
            GridHelper: function () { this.position = { set: () => {} }; this.material = {}; },
            MeshBasicMaterial: function () {},
            Raycaster: function () {}, Vector2: function () {}, FogExp2: function () {},
            DoubleSide: 2
        },
    });
    for (const name of ['state-manager.js', 'math-renderer.js', 'simulation-registry.js',
                        'renderer.js', 'timeline.js', 'plots.js', 'command-handler.js',
                        'inspector.js', 'ui.js']) {
        new vm.Script(fs.readFileSync(path.join(base, name), 'utf8'), { filename: name }).runInContext(ctx);
    }
    return ctx;
}

(async () => {
    try {
        const results = [];
        for (const scenario of JSON.parse(process.env.WS_SCENARIOS)) {
            const ctx = makeCtx(scenario.responses);
            const outcome = await vm.runInContext(scenario.expression, ctx);
            results.push({ scenario: scenario.name, outcome });
        }
        process.stdout.write('WSHARNESS:' + JSON.stringify(results));
        process.exit(0);
    } catch (error) {
        process.stdout.write('WSHARNESS_FAIL:' + error.constructor.name + ':' + error.message);
        process.exit(0);
    }
})();
"""


def _node_available() -> bool:
    return shutil.which("node") is not None


@unittest.skipUnless(_node_available(), "node is required for the workspace JS harness")
class WorkspaceSendPipelineTests(unittest.TestCase):
    """Drive the real shipped command-handler across success and failure paths."""

    @classmethod
    def setUpClass(cls):
        cls.harness = Path(__file__).resolve().parent / "workspace-harness.js"
        cls.harness.write_text(_HARNESS, encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls.harness.unlink(missing_ok=True)

    def _run(self, scenarios: list[dict]) -> dict:
        import os
        import subprocess

        env = dict(os.environ)
        env["WS_FETCH_RESPONSES"] = json.dumps([s["responses"] for s in scenarios][0])
        env["WS_SCENARIOS"] = json.dumps(scenarios)
        proc = subprocess.run(
            ["node", str(self.harness)],
            capture_output=True, text=True, timeout=60, env=env, cwd=Path(__file__).resolve().parents[1],
        )
        combined = proc.stdout + proc.stderr
        self.assertIn("WSHARNESS", combined, f"harness did not run cleanly: {combined[:500]}")
        if combined.startswith("WSHARNESS_FAIL:"):
            self.fail("workspace pipeline rejected: " + combined.split("WSHARNESS_FAIL:", 1)[1])
        payload = combined.split("WSHARNESS:", 1)[1].splitlines()[0]
        return {item["scenario"]: item["outcome"] for item in json.loads(payload)}

    CORE = ("(async () => WSCommands.sendText('create a mobius strip', 'text'))()")

    def test_successful_send_resolves_with_reply_data(self):
        outcomes = self._run([{
            "name": "success",
            "expression": self.CORE,
            "responses": [{"body": {"status": "SUCCESS", "reply": "Created the Mobius strip.", "state": None}}],
        }])
        self.assertEqual(outcomes["success"]["status"], "SUCCESS")
        self.assertEqual(outcomes["success"]["reply"], "Created the Mobius strip.")

    def test_network_failure_returns_null_without_rejecting(self):
        outcomes = self._run([{
            "name": "failure",
            "expression": self.CORE,
            "responses": [{"fail": "Failed to fetch"}],
        }])
        self.assertIsNone(outcomes["failure"])

    def test_backend_error_reports_error_payload_without_rejecting(self):
        # A reachable backend that answers with an error returns the ERROR
        # payload so onReply can surface it; it must never reject.
        outcomes = self._run([{
            "name": "http_error",
            "expression": self.CORE,
            "responses": [{"status": 500, "body": {"status": "ERROR", "reply": "Workspace command failed. See friday.log for details."}}],
        }])
        self.assertEqual(outcomes["http_error"]["status"], "ERROR")
        self.assertIn("failed", outcomes["http_error"]["reply"].lower())

    def test_metrics_reset_after_failure_allowing_retry(self):
        outcomes = self._run([{
            "name": "retry_after_failure",
            "expression": "(async () => { await WSCommands.sendText('a', 'text'); return WSCommands.isBusy(); })()",
            "responses": [{"fail": "Failed to fetch"}],
        }])
        self.assertFalse(outcomes["retry_after_failure"])

    def test_renderer_initialization_and_sync_hologram_plane(self):
        expr = """(() => {
            const canvas = { getBoundingClientRect: () => ({ left: 0, top: 0, width: 800, height: 600 }), addEventListener: () => {} };
            WSRenderer.init(canvas);
            WSRenderer.sync({ objects: [], layers: { grid: true } });
            WSRenderer.sync({ objects: [], layers: { grid: false } });
            WSRenderer.frame({ objects: [], layers: { grid: true }, time: {} }, 0.016);
            return 'OK';
        })()"""
        outcomes = self._run([{
            "name": "renderer_test",
            "expression": expr,
            "responses": [{}],
        }])
        self.assertEqual(outcomes["renderer_test"], "OK")


if __name__ == "__main__":
    unittest.main()
