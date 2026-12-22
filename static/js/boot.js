// Cinematic holographic system initialization engine (boot overlay)
// -------------------------------------------------------------------

(function initSystemInitializationScreen() {
    const overlay = document.getElementById('credit-overlay');
    const canvas = document.getElementById('init-hud-canvas');
    const statusEl = document.getElementById('init-diag-status');
    const fillEl = document.getElementById('init-progress-fill');
    const percentEl = document.getElementById('init-percent-text');

    if (!overlay || !canvas) return;
    const ctx = canvas.getContext('2d');
    const titleEl = document.getElementById('init-main-title');

    // Probe the real backend so the boot sequence reports actual state.
    let health = null;
    (function probeHealth() {
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 3500);
        fetch('/api/health', { signal: controller.signal })
            .then(r => r.json())
            .then(data => { health = data; clearTimeout(timer); })
            .catch(() => { health = { status: 'OFFLINE', checks: {} }; clearTimeout(timer); });
    })();

    function degraded() {
        return !!health && health.status !== 'OPERATIONAL';
    }

    function check(name) {
        return health ? (health.checks[name] || 'unknown') : 'probing';
    }

    function resizeCanvas() {
        const dpr = window.devicePixelRatio || 1;
        canvas.width = window.innerWidth * dpr;
        canvas.height = window.innerHeight * dpr;
    }
    resizeCanvas();
    window.addEventListener('resize', resizeCanvas);

    // Web Audio Initialization SFX
    let audioCtx = null;
    function playInitTone(freq, duration) {
        try {
            if (!audioCtx) {
                const AudioCtx = window.AudioContext || window.webkitAudioContext;
                audioCtx = new AudioCtx();
            }
            if (audioCtx.state === 'suspended') audioCtx.resume();
            const now = audioCtx.currentTime;
            const osc = audioCtx.createOscillator();
            const gain = audioCtx.createGain();
            osc.type = 'sine';
            osc.frequency.setValueAtTime(freq, now);
            gain.gain.setValueAtTime(0.04, now);
            gain.gain.exponentialRampToValueAtTime(0.001, now + duration);
            osc.connect(gain); gain.connect(audioCtx.destination);
            osc.start(now); osc.stop(now + duration);
        } catch (e) {
            // Audio block safety
        }
    }

    // Diagnostic messages resolve from the live /api/health probe.
    const diagSteps = [
        { time: 0,    text: () => "CORE SYSTEM ........ INITIALIZING", tone: 440 },
        { time: 700,  text: () => health ? "CORE SYSTEM ........ ONLINE" : "CORE SYSTEM ........ PROBING", tone: 600 },
        { time: 1400, text: () => "NEURAL LINK ........ " + (health ? (check('gemini_key') === 'ok' ? check('model') : 'KEY MISSING') : 'PROBING'), tone: 750 },
        { time: 2100, text: () => "VISION SYSTEM ...... " + (health ? (check('screen_observer') === 'ok' ? 'READY' : 'STANDBY') : 'PROBING'), tone: 900 },
        { time: 2800, text: () => "MEMORY VAULT ....... " + (health ? (['ok', 'fallback'].includes(check('memory_vault')) ? 'SYNCED' : 'MISSING') : 'PROBING'), tone: 1050 },
        { time: 3500, text: () => "TELEMETRY .......... " + (health ? (check('telemetry') === 'ok' ? 'READY' : 'FAULT') : 'PROBING'), tone: 1200 },
        { time: 4200, text: () => !health ? "SYSTEM CHECK ....... OFFLINE" : (degraded() ? "SYSTEM CHECK ....... DEGRADED" : "SYSTEM CHECK ....... COMPLETE"), tone: 1350 },
        { time: 4700, text: () => !health ? "OFFLINE - CHECK SERVER" : (degraded() ? "DEGRADED MODE - PARTIAL SYSTEMS" : "SYSTEM ONLINE"), tone: 1600 }
    ];

    // Ambient background particles
    const particles = [];
    for (let i = 0; i < 90; i++) {
        particles.push({
            x: (Math.random() - 0.5) * 2,
            y: (Math.random() - 0.5) * 2,
            size: Math.random() * 1.5 + 0.5,
            speed: Math.random() * 0.0015 + 0.0004
        });
    }

    const startTime = performance.now();
    let DURATION = 4900; // 4.9 seconds total initialization timeline
    let holdExtended = false; // degraded/offline boots hold longer to show the verdict
    let playedSteps = {};
    let animFrameId = null;

    function renderInit(now) {
        const elapsed = now - startTime;
        const progress = Math.min(1.0, elapsed / DURATION);

        // Update Progress UI
        const pct = Math.floor(progress * 100);
        if (fillEl) fillEl.style.width = pct + '%';
        if (percentEl) percentEl.textContent = pct + '%';

        // Update Diagnostic Messages (resolved from the live health probe)
        diagSteps.forEach((step, idx) => {
            if (elapsed >= step.time && !playedSteps[idx]) {
                if (statusEl) {
                    statusEl.textContent = step.text();
                    statusEl.style.color = degraded() ? '#ffaa00' : '';
                }
                playInitTone(step.tone, 0.15);
                playedSteps[idx] = true;
            }
        });

        // Reflect the final verdict on the title itself
        if (elapsed >= 4700 && titleEl) {
            titleEl.textContent = !health ? 'OFFLINE' : (health.status === 'OPERATIONAL' ? 'SYSTEM ONLINE' : 'DEGRADED MODE');
            titleEl.style.color = degraded() ? '#ffaa00' : '';
            // Give the user time to read a degraded/offline verdict.
            if (degraded() && !holdExtended) {
                holdExtended = true;
                DURATION = 7500;
            }
        }

        // Canvas HUD Visualization
        const dpr = window.devicePixelRatio || 1;
        const width = canvas.width;
        const height = canvas.height;
        const cx = width / 2;
        const cy = height / 2;

        ctx.clearRect(0, 0, width, height);

        // Space background
        ctx.fillStyle = '#000000';
        ctx.fillRect(0, 0, width, height);

        // Grid lines
        ctx.strokeStyle = 'rgba(0, 240, 255, 0.035)';
        ctx.lineWidth = 1;
        const gridSize = 45 * dpr;
        for (let x = 0; x < width; x += gridSize) {
            ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, height); ctx.stroke();
        }
        for (let y = 0; y < height; y += gridSize) {
            ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(width, y); ctx.stroke();
        }

        // Render background floating dust
        ctx.fillStyle = 'rgba(0, 240, 255, 0.4)';
        particles.forEach(p => {
            p.y -= p.speed;
            if (p.y < -1) p.y = 1;
            const px = cx + p.x * width * 0.5;
            const py = cy + p.y * height * 0.5;
            ctx.beginPath(); ctx.arc(px, py, p.size * dpr, 0, Math.PI * 2); ctx.fill();
        });

        // Central Concentric HUD Rings & Progress Arc
        const tSec = elapsed * 0.001;
        const nodeR = Math.min(width, height) * 0.18;

        ctx.save();
        ctx.shadowColor = '#00f0ff';
        ctx.shadowBlur = 12 * Math.sin(progress * Math.PI);

        // Concentric Ring 1 (Clockwise)
        ctx.beginPath();
        ctx.arc(cx, cy, nodeR, 0, Math.PI * 2);
        ctx.strokeStyle = 'rgba(0, 240, 255, 0.2)';
        ctx.lineWidth = 1.5 * dpr;
        ctx.stroke();

        // Concentric Ring 2 (Dashed Counter-Clockwise)
        ctx.save();
        ctx.translate(cx, cy);
        ctx.rotate(-tSec * 0.6);
        ctx.beginPath();
        ctx.arc(0, 0, nodeR * 1.25, 0, Math.PI * 2);
        ctx.strokeStyle = 'rgba(0, 240, 255, 0.4)';
        ctx.lineWidth = 2 * dpr;
        ctx.setLineDash([14 * dpr, 10 * dpr]);
        ctx.stroke();
        ctx.restore();

        // Radial Progress Arc Tracer (0 to 360 deg)
        ctx.beginPath();
        ctx.arc(cx, cy, nodeR * 1.25, -Math.PI / 2, -Math.PI / 2 + (progress * Math.PI * 2));
        ctx.strokeStyle = 'var(--primary)';
        ctx.lineWidth = 3.5 * dpr;
        ctx.stroke();

        // Central Core Glow Node
        const coreGlow = ctx.createRadialGradient(cx, cy, 0, cx, cy, nodeR * 0.5);
        coreGlow.addColorStop(0, `rgba(255, 255, 255, ${0.4 + progress * 0.6})`);
        coreGlow.addColorStop(0.4, `rgba(0, 240, 255, ${0.3 + progress * 0.5})`);
        coreGlow.addColorStop(1, 'rgba(0, 240, 255, 0)');
        ctx.beginPath();
        ctx.arc(cx, cy, nodeR * 0.5, 0, Math.PI * 2);
        ctx.fillStyle = coreGlow;
        ctx.fill();

        ctx.restore();

        // Animation loop / Completion handoff
        if (elapsed < DURATION) {
            animFrameId = requestAnimationFrame(renderInit);
        } else {
            // Smooth dissolve into the main F.R.I.D.A.Y. HUD interface
            overlay.style.opacity = '0';
            overlay.style.visibility = 'hidden';
            overlay.style.pointerEvents = 'none';
            if (animFrameId) cancelAnimationFrame(animFrameId);
        }
    }

    animFrameId = requestAnimationFrame(renderInit);

    // Failsafe timer (guarantees handoff even if the render loop stalls)
    setTimeout(() => {
        if (overlay.style.visibility !== 'hidden') {
            overlay.style.opacity = '0';
            overlay.style.visibility = 'hidden';
            overlay.style.pointerEvents = 'none';
            if (animFrameId) cancelAnimationFrame(animFrameId);
        }
    }, 7800);
})();
