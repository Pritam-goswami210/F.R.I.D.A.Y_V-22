function appendMessage(sender, text) {
    const chatLog = document.getElementById('chat-log');
    const bubble = document.createElement('div');
    bubble.className = `bubble ${sender}`;
    bubble.textContent = text;
    chatLog.appendChild(bubble);
    chatLog.scrollTop = chatLog.scrollHeight;
}

// Jetify non-critical init errors so a single bad module can't kill the page.
function initSafe(name, fn) {
    try {
        fn();
    } catch (e) {
        if (typeof console !== 'undefined') console.warn('[friday] init error in ' + name + ': ' + e.message);
    }
}

// Approval flow, chat handling, telemetry loop
// ----------------------------------------------

// -------------------------------------------------------------
// APPROVAL FLOW: prompt gate + risky-tool approval bar
// -------------------------------------------------------------
const ApprovalSystem = (function() {
    const bar = document.getElementById('approval-bar');
    const textEl = document.getElementById('approval-text');
    const yesBtn = document.getElementById('approval-approve');
    const noBtn = document.getElementById('approval-deny');

    function show(message, onApprove, onDeny) {
        if (!bar) return;
        textEl.textContent = message;
        bar.classList.add('visible');
        yesBtn.onclick = () => { hide(); onApprove(); };
        noBtn.onclick = () => { hide(); onDeny(); };
    }
    function hide() {
        if (bar) bar.classList.remove('visible');
    }
    return { show, hide };
})();

function setStatus(text) {
    document.getElementById('status-text').textContent = text;
}

async function postJSON(url, payload) {
    const res = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
    });
    // Always answer with a JSON-shaped payload: a proxy/HTML error page must
    // surface as a readable status, not as a generic "connection error".
    let data = null;
    try { data = await res.json(); } catch (_) { data = null; }
    if (data && typeof data === 'object') return data;
    if (res.ok) return { status: 'ERROR', response: '', message: 'Core returned an unreadable response (HTTP ' + res.status + '). See friday.log for details.' };
    return { status: 'ERROR', response: '', message: 'Core request failed with HTTP ' + res.status + '.' };
}

// One-shot truth sync for the HUD: the core version and system status come
// from /api/health instead of stale hardcoded text.
async function syncCoreStatus() {
    try {
        const res = await fetch('/api/health');
        if (!res.ok) return;
        const data = await res.json();
        const core = document.getElementById('tele-core');
        if (core && data.checks && data.checks.version) core.textContent = 'FRIDAY_v' + data.checks.version;
        const status = document.getElementById('tele-status');
        if (status && data.status) status.textContent = data.status;
    } catch (_) { /* offline: keep the static labels */ }
}
syncCoreStatus();

// -------------------------------------------------------------
// LOCAL MODELS (OLLAMA): select, verify, and connect to a locally
// hosted Gemma 3 / Qwen 3 model for F.R.I.D.A.Y. conversations.
// -------------------------------------------------------------
const LocalModelSystem = (function () {
    const panel = document.getElementById('local-model-panel');
    const select = document.getElementById('local-model-select');
    const connectBtn = document.getElementById('local-model-connect');
    const disconnectBtn = document.getElementById('local-model-disconnect');
    const refreshBtn = document.getElementById('local-model-refresh');
    const statusEl = document.getElementById('local-model-status');
    const errorEl = document.getElementById('local-model-error');
    const endpointEl = document.getElementById('local-endpoint-value');

    let models = []; // { name, family }
    let connected = false;
    let connecting = false;

    function showError(message) {
        if (!errorEl) return;
        errorEl.textContent = message || '';
        errorEl.classList.toggle('show', !!message);
    }
    function setConnecting(state) {
        connecting = !!state;
        if (connectBtn) connectBtn.disabled = state || !connectedEnabled();
        if (disconnectBtn) disconnectBtn.disabled = state;
    }
    function connectedEnabled() {
        return select && models.length > 0;
    }
    function renderStatus(payload) {
        if (!panel || !statusEl) return;
        connected = !!payload.connected;
        const model = payload.model || '';
        const family = payload.family || '';
        if (connectBtn) {
            connectBtn.disabled = !connectedEnabled() || connecting;
            connectBtn.style.display = connected ? 'none' : 'inline-block';
            connectBtn.textContent = connected ? 'Connected' : 'Connect to Local Model';
        }
        if (disconnectBtn) disconnectBtn.style.display = connected ? 'inline-block' : 'none';
        if (statusEl) {
            statusEl.className = 'lm-status ' + (connected ? 'lm-on' : 'lm-off');
            if (connected && model) {
                statusEl.textContent = 'Connected: ' + (family || 'Local Model') + ' (' + model + ')';
                statusEl.style.display = 'block';
            } else if (!connected && payload.error) {
                statusEl.textContent = 'Not connected: ' + payload.error;
                statusEl.style.display = 'block';
            } else if (!connected) {
                statusEl.textContent = 'Not connected';
                statusEl.style.display = 'block';
            }
        }
        showError(!connected && payload.error ? payload.error : '');
    }
    async function loadModels() {
        if (!select) return;
        setConnecting(true);
        showError('');
        try {
            const res = await fetch('/api/ollama/models');
            let data = { models: [], error: '' };
            try { data = await res.json(); } catch (_) { data = { models: [], error: 'Ollama is not reachable.' }; }
            models = Array.isArray(data.models) ? data.models : [];
            select.replaceChildren();
            if (models.length === 0) {
                const none = document.createElement('option');
                none.textContent = 'No local models found';
                none.disabled = true;
                none.selected = true;
                select.appendChild(none);
                if (data.error) showError(data.error);
            } else {
                models.forEach((item) => {
                    const option = document.createElement('option');
                    option.value = item.name;
                    option.textContent = (item.family || 'Local Model') + ' (' + item.name + ')';
                    select.appendChild(option);
                });
            }
        } catch (e) {
            models = [];
            showError('Could not reach Ollama at the configured endpoint.');
        } finally {
            setConnecting(false);
        }
    }
    async function syncStatus() {
        try {
            const res = await fetch('/api/ollama/status');
            let data = { connected: false, model: '', family: '', error: '' };
            try { data = await res.json(); } catch (_) { data = { connected: false, error: 'Status check failed.' }; }
            renderStatus(data);
        } catch (_) {
            renderStatus({ connected: false, error: 'Status check failed.' });
        }
    }
    async function connect() {
        if (!select || connected || connecting) return;
        const model = select.value;
        if (!model || model.startsWith('No local models')) {
            showError('Select a Gemma 3 or Qwen 3 model first.');
            return;
        }
        showError('');
        setConnecting(true);
        try {
            const res = await fetch('/api/ollama/connect', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ model }),
            });
            const data = await res.json();
            if (!res.ok || data.status !== 'SUCCESS') {
                showError(data.message || 'Connection failed.');
                setConnecting(false);
                return;
            }
            await syncStatus();
        } catch (e) {
            showError('Connection failed: ' + (e && e.message ? e.message : String(e)));
            setConnecting(false);
        }
    }
    async function disconnect() {
        setConnecting(true);
        try {
            const res = await fetch('/api/ollama/disconnect', { method: 'POST' });
            const data = await res.json();
            if (!res.ok || data.status !== 'SUCCESS') {
                showError(data.message || 'Disconnect failed.');
                setConnecting(false);
                return;
            }
            await syncStatus();
        } catch (e) {
            showError('Disconnect failed: ' + (e && e.message ? e.message : String(e)));
            setConnecting(false);
        }
    }
    function init() {
        if (!panel) return;
        if (endpointEl) endpointEl.textContent = 'http://localhost:11434';
        refreshBtn.addEventListener('click', () => { loadModels(); syncStatus(); });
        connectBtn.addEventListener('click', connect);
        disconnectBtn.addEventListener('click', disconnect);
        loadModels();
        syncStatus();
    }
    return { init, loadModels, syncStatus, connect, disconnect };
})();
LocalModelSystem.init();

function displayResponse(data) {
    appendMessage('bot', data.response || data.message || "The core returned no response.");
    if (data.status === 'SUCCESS' && data.response) {
        VoiceSystem.speak(data.response);
    }
    if (Array.isArray(data.steps) && data.steps.length > 0) {
        setStatus('ACTIONS: ' + data.steps.slice(0, 3).join(' > ').toUpperCase());
    }
    // Weather visualization: render the three coordinated panels when the core
    // returns a structured weather payload. Ordinary conversations leave the
    // weather panel hidden.
    if (data.weather) {
        WeatherSystem.render(data.weather);
    } else if (data.weather_error) {
        WeatherSystem.renderError(data.weather_error);
    } else {
        WeatherSystem.hide();
    }
    // Visual briefing: the information panel plus its independent cursor is
    // driven by any structured payload the brain attaches to a reply.
    if (window.BriefingSystem) {
        if (data.briefing) BriefingSystem.render(data.briefing);
        else if (BriefingSystem.visible && !data.weather) BriefingSystem.hide();
    }
}

function handleStatusPayload(data) {
    if (data.status !== 'WAITING_FOR_USER_APPROVAL') return false;
    const endpoint = data.gate === 'tools' ? '/api/confirm/tools' : '/api/confirm';
    appendMessage('bot', data.message || 'Approval required.');
    ApprovalSystem.show(
        data.message || 'Approve this action?',
        async () => {
            setStatus('APPROVED - EXECUTING...');
            try {
                const res = await postJSON(endpoint, { approve: true });
                if (!handleStatusPayload(res)) displayResponse(res);
            } finally {
                setStatus('SYSTEM STANDBY');
            }
        },
        async () => {
            try {
                await postJSON(endpoint, { approve: false });
                appendMessage('bot', 'Request cancelled.');
            } finally {
                setStatus('SYSTEM STANDBY');
            }
        }
    );
    return true;
}

let _sending = false;

async function processInput() {
    const input = document.getElementById('text-input');
    const msg = input.value.trim();
    if (!msg || _sending) return;

    _sending = true;
    const sendBtn = document.getElementById('send-btn');
    if (sendBtn) sendBtn.disabled = true;
    
    input.value = '';
    appendMessage('user', msg);
    setStatus('CORE PROCESSING...');

    // Trigger SPEAKING state on Waveform when processing response
    if (WaveformSystem) WaveformSystem.setState('SPEAKING');

    try {
        const data = await postJSON('/api/chat', { prompt: msg });
        if (!handleStatusPayload(data)) {
            displayResponse(data);
        }
    } catch (e) {
        console.error(e);
        appendMessage('bot', "Connection error with core system.");
    } finally {
        _sending = false;
        if (sendBtn) sendBtn.disabled = false;
        if (!VoiceSystem.isRecording()) setStatus('SYSTEM STANDBY');
        // Return waveform state to IDLE (or LISTENING if mic is active)
        if (WaveformSystem && WaveformSystem.getState() !== 'LISTENING') {
            WaveformSystem.setState('IDLE');
        }
    }
}

// SEND BUTTON: click to send the typed message.
document.getElementById('send-btn').addEventListener('click', () => processInput());

document.getElementById('text-input').addEventListener('keydown', (e) => { 
    if (e.key === 'Enter') processInput(); 
});

// MIC BUTTON: if text is typed, send it; otherwise tap to record, tap again to send the transcribed directive
document.getElementById('mic-btn').addEventListener('click', async () => {
    // If there's typed text, send it as a chat message instead of recording.
    const textInput = document.getElementById('text-input');
    if (!VoiceSystem.isRecording() && textInput && textInput.value.trim()) {
        processInput();
        return;
    }
    if (VoiceSystem.isRecording()) {
        setStatus('DECODING VOICE...');
        if (WaveformSystem) WaveformSystem.setState('SPEAKING');
        try {
            const blob = await VoiceSystem.stopRecording();
            const transcript = await VoiceSystem.transcribe(blob);
            appendMessage('user', transcript);
            const data = await postJSON('/api/chat', { prompt: transcript });
            if (!handleStatusPayload(data)) displayResponse(data);
        } catch (e) {
            appendMessage('bot', 'Voice decode failed: ' + e.message);
        } finally {
            setStatus('SYSTEM STANDBY');
            if (WaveformSystem) WaveformSystem.setState('IDLE');
        }
        return;
    }
    try {
        await VoiceSystem.startRecording();
        setStatus('LISTENING... TAP MIC TO SEND');
        if (WaveformSystem) WaveformSystem.setState('LISTENING');
    } catch (e) {
        appendMessage('bot', 'Microphone unavailable: ' + e.message);
    }
});        document.getElementById('office-btn').addEventListener('click', () => {
            // Internal navigation inside this window (like WORKSPACE / API HUB).
            // Never opens a new tab, external browser, or separate app window.
            window.location.href = '/office';
        });

// BRAIN BUTTON: shift into the neural network visualizer served at /neural.
document.getElementById('brain-btn').addEventListener('click', () => {
    window.location.href = '/neural';
});

// WORKSPACE BUTTON: open F.R.I.D.A.Y.'s holographic simulation lab.
document.getElementById('workspace-btn').addEventListener('click', () => {
    window.location.href = '/workspace';
});

document.getElementById('api-hub-btn').addEventListener('click', () => {
    window.location.href = '/api-hub';
});

// BRIEFING BUTTON: cycle the bundled offline demo briefings (RTX 5080, Chaplin).
// Real replies populate the same panel through data.briefing from /api/chat.
let _briefingDemoIndex = 0;
const _briefingDemoTopics = ['rtx5080', 'chaplin'];
const _briefingBtn = document.getElementById('briefing-btn');
if (_briefingBtn) {
    _briefingBtn.addEventListener('click', () => {
        if (!window.BriefingSystem) return;
        const topic = _briefingDemoTopics[_briefingDemoIndex % _briefingDemoTopics.length];
        _briefingDemoIndex += 1;
        BriefingSystem.demo(topic);
    });
}

document.getElementById('reset-btn').addEventListener('click', async () => {
    try {
        await postJSON('/api/reset', {});
        appendMessage('bot', 'Conversation memory cleared.');
    } catch (e) {
        appendMessage('bot', 'Reset failed: ' + e.message);
    }
});

// CAMERA VISION: visible opt-in, one-frame analysis, no recording.
const workspaceBadgeDot = document.getElementById('workspace-badge-dot');
const workspaceBadgeText = document.getElementById('workspace-badge-text');
const cameraButton = document.getElementById('camera-btn');
const analyzeCameraButton = document.getElementById('analyze-camera-btn');

function setWorkspaceBadgeOnline() {
    if (!workspaceBadgeDot || !workspaceBadgeText) return;
    workspaceBadgeDot.className = 'badge-on';
    workspaceBadgeText.textContent = 'WORKSPACE ONLINE';
}

function setWorkspaceBadgeOffline() {
    if (!workspaceBadgeDot || !workspaceBadgeText) return;
    workspaceBadgeDot.className = 'badge-off';
    workspaceBadgeText.textContent = 'WORKSPACE OFFLINE';
}

function setTeleLab(status) {
    const tele = document.getElementById('tele-lab');
    if (tele) tele.textContent = status;
}

let cameraEnabled = false;

async function setCameraVision(enabled) {
    const response = await postJSON('/api/privacy', { camera_vision: enabled });
    if (response.status !== 'SUCCESS') throw new Error(response.message || 'Could not change camera setting.');
}

initSafe('workspace-badge', () => {
    setWorkspaceBadgeOffline();
    setTeleLab('STANDBY');
});

// WORKSPACE LINK: probe the workspace engine so the main HUD badge shows a
// real connection, mirroring the telemetry/memory panel patterns above.
async function probeWorkspaceLink() {
    try {
        const res = await fetch('/api/workspace/state');
        if (!res.ok) throw new Error('workspace api ' + res.status);
        const data = await res.json();
        if (data && data.status === 'SUCCESS' && data.state) {
            setWorkspaceBadgeOnline();
            const objects = Array.isArray(data.state.objects) ? data.state.objects.length : 0;
            setTeleLab(objects > 0 ? 'ACTIVE: ' + objects + ' OBJ' : 'READY');
        } else {
            throw new Error('unexpected workspace response');
        }
    } catch (e) {
        setWorkspaceBadgeOffline();
        setTeleLab('STANDBY');
    }
}

setInterval(probeWorkspaceLink, 5000);
probeWorkspaceLink();

cameraButton.addEventListener('click', async () => {
    try {
        if (!cameraEnabled) {
            setStatus('STARTING CAMERA...');
            await setCameraVision(true);
            await window.FridayCamera.start();
            cameraEnabled = true;
            document.body.classList.add('camera-active');
            cameraButton.textContent = 'CAMERA ON';
            analyzeCameraButton.disabled = false;
            document.getElementById('tele-gesture').textContent = 'CAMERA ACTIVE';
            appendMessage('bot', 'Camera is on. I only analyze a frame when you press ANALYZE CAMERA.');
        } else {
            window.FridayCamera.stop();
            await setCameraVision(false);
            cameraEnabled = false;
            document.body.classList.remove('camera-active');
            cameraButton.textContent = 'CAMERA OFF';
            analyzeCameraButton.disabled = true;
        }
    } catch (error) {
        // A failed permission request must not leave server-side vision on.
        try { await setCameraVision(false); } catch (_) { /* best effort */ }
        window.FridayCamera.stop();
        cameraEnabled = false;
        document.body.classList.remove('camera-active');
        cameraButton.textContent = 'CAMERA OFF';
        analyzeCameraButton.disabled = true;
        appendMessage('bot', 'Camera unavailable: ' + error.message);
    } finally {
        if (!cameraEnabled) setStatus('SYSTEM STANDBY');
    }
});

analyzeCameraButton.addEventListener('click', async () => {
    if (!cameraEnabled) return;
    try {
        setStatus('ANALYZING CAMERA VIEW...');
        const image = await window.FridayCamera.frame();
        if (!image) throw new Error('Could not capture a camera frame.');
        const form = new FormData();
        form.append('image', image, 'camera.jpg');
        const response = await fetch('/api/vision/analyze', { method: 'POST', body: form });
        const data = await response.json();
        displayResponse(data);
    } catch (error) {
        appendMessage('bot', 'Camera analysis failed: ' + error.message);
    } finally {
        setStatus('SYSTEM STANDBY');
    }
});

// -------------------------------------------------------------
// Telemetry & Speedometer Update Loop
// -------------------------------------------------------------
setInterval(async () => {
    let cpuVal = null, ramVal = null, gpuVal = null;
    try {
        const res = await fetch('/api/stats');
        if (res.ok) {
            const data = await res.json();
            cpuVal = data.cpu !== undefined ? data.cpu : null;
            ramVal = data.ram !== undefined ? data.ram : null;
            gpuVal = data.gpu !== undefined ? data.gpu : null;
        }
    } catch (e) {
        // Leave values null on connection loss; gauges show N/A truthfully.
    }

    document.getElementById('tele-cpu').textContent = (cpuVal !== null && cpuVal !== 'N/A') ? Math.round(cpuVal) + '%' : 'N/A';
    document.getElementById('tele-ram').textContent = (ramVal !== null && ramVal !== 'N/A') ? Math.round(ramVal) + '%' : 'N/A';
    document.getElementById('tele-gpu').textContent = (gpuVal !== null && gpuVal !== 'N/A') ? Math.round(gpuVal) + '%' : 'N/A';

    updateGauge('cpu-gauge-arc', 'cpu-gauge-val', cpuVal);
    updateGauge('ram-gauge-arc', 'ram-gauge-val', ramVal);
    updateGauge('gpu-gauge-arc', 'gpu-gauge-val', gpuVal);
}, 1500);

// -------------------------------------------------------------
// MEMORY Layers Panel (V14: live vault-first memory telemetry)
// -------------------------------------------------------------
function formatChars(count) {
    const value = Number(count) || 0;
    return value >= 1000 ? (Math.round(value / 100) / 10) + 'k' : String(value);
}

async function updateMemoryPanel() {
    let working, semantic, state, vault;
    try {
        const res = await fetch('/api/memory');
        if (!res.ok) throw new Error('memory api ' + res.status);
        const data = await res.json();
        working = (data.working_turns || 0) + ' turn(s) / ' + formatChars(data.working_chars) + ' ch';
        semantic = (data.semantic_vectors || 0) + ' vec · ' + (data.semantic_backend || '?');
        state = (data.state_keys || 0) + ' key(s)';
        vault = (data.vault_notes || 0) + ' note(s)';
    } catch (e) {
        working = semantic = state = vault = 'UNKNOWN';
    }
    const el = id => document.getElementById(id);
    if (el('mem-working')) el('mem-working').textContent = working;
    if (el('mem-semantic')) el('mem-semantic').textContent = semantic;
    if (el('mem-state')) el('mem-state').textContent = state;
    if (el('mem-vault')) el('mem-vault').textContent = vault;
}

setInterval(updateMemoryPanel, 5000);
updateMemoryPanel();


// -------------------------------------------------------------
// WEATHER VISUALIZATION SYSTEM
// The three panels (MAP / TEMPERATURE BARS / WEATHER) are canvas drawings
// produced by weather_visual.js, which adapts Roamies' map, bars and card
// renderers (AGPL-3.0; see THIRD_PARTY_NOTICES.md). This adapter only
// forwards the server's structured weather payload and mirrors the values
// as plain text for screen readers. No model-written markup is executed.
// -------------------------------------------------------------
const WeatherSystem = (function () {
    function summary(weather) {
        const loc = weather.location || {};
        const cur = weather.current || {};
        const today = weather.today || {};
        const unit = weather.unit === 'fahrenheit' ? 'F' : 'C';
        const where = [loc.name, loc.admin1, loc.country].filter(Boolean).join(', ');
        const parts = [];
        if (where) parts.push('Location: ' + where);
        if (cur.condition) parts.push('Conditions: ' + cur.condition);
        if (cur.temperature !== undefined && cur.temperature !== null) parts.push('Temperature: ' + Math.round(cur.temperature) + ' degrees ' + unit);
        if (cur.feels_like !== undefined && cur.feels_like !== null) parts.push('Feels like: ' + Math.round(cur.feels_like) + ' degrees ' + unit);
        if (cur.humidity !== undefined && cur.humidity !== null) parts.push('Humidity: ' + Math.round(cur.humidity) + ' percent');
        if (cur.wind_speed !== undefined && cur.wind_speed !== null) parts.push('Wind: ' + Math.round(cur.wind_speed) + ' km/h');
        if (today.min_temperature !== undefined && today.max_temperature !== undefined) {
            parts.push('Today: ' + Math.round(today.min_temperature) + ' to ' + Math.round(today.max_temperature) + ' degrees ' + unit + (today.condition ? ', ' + today.condition : ''));
        }
        if (weather.updated_at) parts.push('Updated: ' + weather.updated_at);
        if (weather.source) parts.push(weather.source);
        return parts.join('. ');
    }

    function render(weather) {
        if (!window.WeatherVisual) return;
        window.WeatherVisual.render(weather);
        const sr = document.getElementById('weather-answer-body');
        if (sr) sr.textContent = summary(weather);
    }

    function renderError(message) {
        if (!window.WeatherVisual || !window.WeatherVisual.renderError) return;
        window.WeatherVisual.renderError(message);
        const sr = document.getElementById('weather-answer-body');
        if (sr) sr.textContent = message || 'Weather data is unavailable right now.';
    }

    function hide() {
        if (window.WeatherVisual) window.WeatherVisual.hide();
        const sr = document.getElementById('weather-answer-body');
        if (sr) sr.textContent = '';
    }

    return { render: render, renderError: renderError, hide: hide };
})();
