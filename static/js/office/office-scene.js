// ---------------------------------------------------------------------------
// F.R.I.D.A.Y. OFFICE — pixel-art scene renderer.
//
// Original, dependency-free implementation for the F.R.I.D.A.Y. Flask/JS
// stack (the agent-office reference is MIT but its frontend is a separate
// npm stack; only broad concepts were borrowed, no code or artwork).
//
// Design:
// - One fixed logical canvas (480x272 = 30x17 tiles of 16px), upscaled with
//   CSS `image-rendering: pixelated` so every pixel edge stays crisp.
// - Static map (floor, walls, desks, plants, meeting room, lobby) is drawn
//   ONCE into an offscreen canvas; each frame only repaints the dynamic
//   layer (characters, screens, bubbles, badges) on top of it.
// - Animations are state-driven: the renderer never invents activity, it
//   only visualizes statuses that the real backend reports.
// ---------------------------------------------------------------------------

(function () {
    "use strict";

    const T = 16;                      // tile size in logical pixels
    const COLS = 30, ROWS = 17;
    const W = COLS * T, H = ROWS * T;

    // -- palette (F.R.I.D.A.Y. midnight-blue/slate/cyan identity) ----------
    const C = {
        wallTop: "#1b2737", wall: "#2b3a4f", wallDark: "#223043",
        wainscot: "#3a4a60", skirting: "#17212f",
        floorWoodLight: "#7a5230", floorWoodDark: "#6a4629",
        floorCarpetA: "#14283c", floorCarpetB: "#0f2233",
        carpetAccent: "#1c3a55",
        deskTop: "#4d3728", deskSide: "#3a2a1e", deskLeg: "#241a12",
        monitorFrame: "#0d1520", monitorScreen: "#06202c",
        screenGlow: "#00f0ff", screenDim: "#0a3a4c",
        chair: "#31465e", chairLeg: "#22303f",
        plant: "#2f8a4e", plantDark: "#1f6a3a", pot: "#8a5a34", potDark: "#6d4325",
        shelf: "#5a4632", shelfDark: "#40301f", bookA: "#c94f4f", bookB: "#4fa3d8", bookC: "#d8c24f", bookD: "#7bc98a",
        rugA: "#233c58", rugB: "#2c4a6b",
        metal: "#5a6b7e", metalDark: "#41505f",
        glass: "#9fd8e8", glassDark: "#2b5d78",
        lampOff: "#2a3340", lampOn: "#ffd166", lampGlow: "rgba(255, 209, 102, 0.35)",
        white: "#e8f6ff", grey: "#9fb3c8", dark: "#0a1119",
        cyan: "#00f0ff", amber: "#ffb347", red: "#ff5470", green: "#57e389", violet: "#b58cff",
        skin: "#f0c39b", skinDark: "#d9a87d",
        shadow: "rgba(4, 10, 18, 0.35)"
    };

    // One desk per real office role; seats face north toward the monitor.
    const DESKS = {
        coordinator: { x: 2, y: 3, shirt: "#4fd8e8" },
        researcher:  { x: 6, y: 3, shirt: "#5ee08c" },
        analyst:     { x: 10, y: 3, shirt: "#ffb35c" },
        developer:   { x: 4, y: 8, shirt: "#b98cf0" },
        documenter:  { x: 9, y: 8, shirt: "#6bb8f0" },
        verifier:    { x: 18, y: 3, shirt: "#ffd166" }
    };
    const DESK_IDS = Object.keys(DESKS);

    // Seat position (logical px) — agent sits in the chair in front of the desk.
    function seatPos(roleId) {
        const d = DESKS[roleId];
        if (!d) return null;
        return { x: (d.x + 1) * T, y: (d.y + 1) * T + 5 };
    }
    function roomPos(room, roleId, index) {
        const seats = {
            lounge: [{ x: 8 * T, y: 10 * T }, { x: 11 * T, y: 10 * T }, { x: 14 * T, y: 12 * T }],
            research: [{ x: 4 * T, y: 5 * T }, { x: 8 * T, y: 5 * T }, { x: 12 * T, y: 8 * T }],
            collaboration: [{ x: 21 * T, y: 7 * T }, { x: 25 * T, y: 7 * T }, { x: 23 * T, y: 10 * T }],
            creative: [{ x: 4 * T, y: 12 * T }, { x: 9 * T, y: 12 * T }, { x: 14 * T, y: 14 * T }],
            engineering: [{ x: 20 * T, y: 12 * T }, { x: 24 * T, y: 12 * T }, { x: 27 * T, y: 14 * T }],
            rest: [{ x: 4 * T, y: 9 * T }, { x: 8 * T, y: 9 * T }, { x: 12 * T, y: 11 * T }],
            command: [{ x: 12 * T, y: 5 * T }, { x: 16 * T, y: 5 * T }, { x: 20 * T, y: 5 * T }]
        };
        const list = seats[room] || seats.command;
        return list[Math.abs((index || 0) + String(roleId || "").length) % list.length];
    }
    const AISLE_Y = 6 * T + 8;         // walking aisle between desk bands
    const LOBBY_X = 15 * T;            // lobby centre (entrance corridor)
    const LOBBY_Y = 13 * T + 8;        // lobby band near the entrance
    const COFFEE = { x: 3 * T, y: 13 * T + 2 };

    function clamp(v, a, b) { return Math.max(a, Math.min(b, v)); }

    class OfficeScene {
        constructor(canvas, opts) {
            this.canvas = canvas || null;
            this.opts = opts || {};
            this.onSelect = typeof this.opts.onSelect === "function" ? this.opts.onSelect : function () {};
            this.agents = [];                     // roster from the real backend
            this.box = {};                        // per-agent renderer state
            this.selected = null;
            this.pool = { workers: 0, active: 0 };
            this.layout = null;
            this.room = "operations";
            this.running = false;
            this.lastFrame = 0;
            this.staticLayer = null;

            if (this.canvas) {
                this.canvas.width = W;
                this.canvas.height = H;
            }
            this.cx = canvas ? canvas.getContext("2d") : null;
            if (this.cx) {
                this.cx.imageSmoothingEnabled = false;
            }
            this._buildStaticLayer();
            this._bindClick();
            this._bindVisibility();
        }

        // ------------------------------------------------- public API ----
        setAgents(roster) {
            const list = Array.isArray(roster) ? roster : [];
            const seen = new Set();
            const roomIndexes = {};
            for (const agent of list) {
                if (!agent || typeof agent.id !== "string") continue;
                seen.add(agent.id);
                let state = this.box[agent.id];
                const isNew = !state;
                if (!state) {
                    state = this._newAgentState(agent.id);
                    this.box[agent.id] = state;
                }
                const previousRoom = state.room;
                state.status = String(agent.status || "IDLE");
                state.stage = agent.stage ? String(agent.stage) : null;
                state.queue = Number(agent.queue_length) || 0;
                state.room = String(agent.room || "operations");
                state.gender = String((agent.presentation || {}).gender || "unspecified");
                state.hair = String((agent.appearance || {}).hair || "");
                state.skin = String((agent.appearance || {}).skin || "");
                state.outfit = String((agent.appearance || {}).outfit || "");
                if (this.room !== "operations" && (isNew || previousRoom !== state.room)) {
                    const roomIndex = roomIndexes[state.room] || 0;
                    const target = roomPos(this.room, agent.id, roomIndex);
                    roomIndexes[state.room] = roomIndex + 1;
                    if (target) { state.x = target.x; state.y = target.y; state.mode = "stand"; state.path = []; }
                }
                // Movement decisions react only to real status changes.
                if (state.status !== state.lastStatus) {
                    state.lastStatus = state.status;
                    state.wanderTimer = 20 + Math.random() * 25; // reset idle wander
                    if (state.status === "IDLE" && state.mode === "sit") {
                        // stay seated; mode drives itself below
                    }
                }
            }
            // Drop renderer state for roles that disappeared from the roster.
            for (const key of Object.keys(this.box)) {
                if (!seen.has(key)) delete this.box[key];
            }
            this.agents = list.slice();
        }

        setPool(pool) {
            if (pool && typeof pool === "object") {
                this.pool = { workers: Number(pool.workers) || 0, active: Number(pool.active) || 0 };
            }
        }

        setSelected(id) {
            this.selected = id || null;
        }

        setLayout(layout) {
            this.layout = layout && typeof layout === "object" ? layout : null;
        }

        setRoom(room) {
            this.room = String(room || "operations");
            this._buildStaticLayer();
            const roomIndex = {};
            for (const agent of this.agents) {
                const state = this.box[agent.id];
                if (!state) continue;
                const target = this.room === "operations" ? seatPos(agent.id) : roomPos(this.room, agent.id, roomIndex[this.room] || 0);
                roomIndex[this.room] = (roomIndex[this.room] || 0) + 1;
                if (target) {
                    state.x = target.x; state.y = target.y; state.path = [];
                    state.mode = this.room === "operations" ? "sit" : "stand";
                }
            }
        }

        // Transient reactions driven by REAL backend events (task_completed /
        // task_failed) — the scene never fabricates these by itself.
        flashCompleted(agentId) {
            const state = this.box[agentId];
            if (state) { state.celebrateUntil = performance.now() + 5000; }
        }
        flashFailed(agentId) {
            const state = this.box[agentId];
            if (state) { state.failUntil = performance.now() + 8000; }
        }

        start() {
            if (this.running || !this.cx) return;
            this.running = true;
            this.lastFrame = performance.now();
            const frame = (now) => {
                if (!this.running) return;
                const dt = clamp(now - this.lastFrame, 0, 100) / 1000;
                this.lastFrame = now;
                this._update(dt, now);
                this._draw(now);
                this._raf = requestAnimationFrame(frame);
            };
            this._raf = requestAnimationFrame(frame);
        }

        destroy() {
            this.running = false;
            if (this._raf) cancelAnimationFrame(this._raf);
            this._raf = null;
            if (this._clickHandler && this.canvas) {
                this.canvas.removeEventListener("click", this._clickHandler);
                this._clickHandler = null;
            }
            if (this._visHandler) {
                document.removeEventListener("visibilitychange", this._visHandler);
                this._visHandler = null;
            }
            this.box = {};
            this.agents = [];
        }

        // ------------------------------------------------- internals ------
        _newAgentState(id) {
            const seat = seatPos(id) || { x: LOBBY_X, y: LOBBY_Y };
            return {
                id: id,
                x: seat.x, y: seat.y,
                mode: "sit",                    // sit | stand | walk
                facing: "up",
                path: [],
                status: "IDLE",
                lastStatus: "",
                stage: null,
                queue: 0,
                room: "operations",
                gender: "unspecified",
                hair: "",
                skin: "",
                outfit: "",
                wanderTimer: 30,
                wanderPhase: null,              // null | coffee | returning
                celebrateUntil: 0,
                failUntil: 0,
                bobSeed: Math.random() * Math.PI * 2
            };
        }

        _bindVisibility() {
            const vis = () => {
                if (document.hidden) {
                    if (this.running) {
                        this.running = false;
                        if (this._raf) cancelAnimationFrame(this._raf);
                        this._raf = null;
                        this._pausedByVisibility = true;
                    }
                } else if (this._pausedByVisibility) {
                    this._pausedByVisibility = false;
                    this.start();
                }
            };
            document.addEventListener("visibilitychange", vis);
            this._visHandler = vis;
        }

        _bindClick() {
            if (!this.canvas) return;
            const handler = (event) => {
                const rect = this.canvas.getBoundingClientRect();
                if (!rect.width || !rect.height) return;
                const lx = (event.clientX - rect.left) * (W / rect.width);
                const ly = (event.clientY - rect.top) * (H / rect.height);
                let best = null, bestDist = 15;
                for (const agent of this.agents) {
                    const state = this.box[agent.id];
                    if (!state) continue;
                    const d = Math.hypot(lx - state.x, ly - (state.y - 6));
                    if (d < bestDist) { best = agent.id; bestDist = d; }
                }
                this.onSelect(best);   // null clears the selection
            };
            this.canvas.addEventListener("click", handler);
            this._clickHandler = handler;
        }

        // ------------------------------------------------- simulation ------
        _pathTo(state, tx, ty, arriveMode) {
            // Cosmetically sane route: nearest aisle Y, then across, then up/down.
            const fromAisle = Math.abs(state.y - AISLE_Y) <= Math.abs(state.y - LOBBY_Y) ? AISLE_Y : LOBBY_Y;
            const path = [];
            if (Math.abs(state.y - fromAisle) > 2) path.push({ x: state.x, y: fromAisle, facing: state.y > fromAisle ? "up" : "down" });
            if (Math.abs(state.x - tx) > 2) path.push({ x: tx, y: fromAisle, facing: tx > state.x ? "right" : "left" });
            path.push({ x: tx, y: ty, facing: ty > fromAisle ? "down" : "up" });
            state.path = path;
            state.arriveMode = arriveMode;
            state.mode = "walk";
        }

        _update(dt, now) {
            const speed = 34; // logical px per second
            const roomIndexes = {};
            for (const agent of this.agents) {
                const state = this.box[agent.id];
                if (!state) continue;
                const roomIndex = roomIndexes[state.room] || 0;
                roomIndexes[state.room] = roomIndex + 1;
                const seat = this.room === "operations"
                    ? (seatPos(agent.id) || roomPos("command", agent.id, roomIndex))
                    : roomPos(this.room, agent.id, roomIndex);
                if (!seat) continue;
                const status = state.status;

                if (status === "WORKING" || status === "THINKING" || status === "VERIFYING") {
                    if (state.mode === "walk") { /* keep walking to seat */ }
                    else if (state.mode !== "sit") {
                        this._pathTo(state, seat.x, seat.y, "sit");
                    }
                } else if (status === "QUEUED") {
                    if (state.mode !== "walk" && Math.hypot(state.x - (seat.x + 12), state.y - (seat.y + 14)) > 6) {
                        this._pathTo(state, seat.x + 12, seat.y + 14, "stand");
                    }
                } else if (status === "BLOCKED") {
                    if (state.mode !== "walk" && Math.hypot(state.x - LOBBY_X, state.y - LOBBY_Y) > 6) {
                        this._pathTo(state, LOBBY_X, LOBBY_Y, "stand");
                    }
                } else if (status === "IDLE") {
                    // Occasional stretch: walk to the coffee corner and back.
                    if (state.mode === "walk" && state.wanderPhase === null) {
                        state.wanderPhase = "coffee";
                    } else if (state.mode !== "walk") {
                        state.wanderTimer -= dt;
                        if (state.wanderPhase === "coffee" && state.mode === "stand") {
                            state.wanderTimer -= dt * 6;   // linger briefly
                        }
                        if (state.wanderTimer <= 0 && !state.wanderPhase) {
                            this._pathTo(state, COFFEE.x + 4, COFFEE.y, "stand");
                            state.wanderPhase = "coffee";
                        } else if (state.wanderPhase === "coffee" && state.mode === "stand" && state.wanderTimer <= -6) {
                            this._pathTo(state, seat.x, seat.y, "sit");
                            state.wanderPhase = null;
                            state.wanderTimer = 30 + Math.random() * 30;
                        }
                    }
                }

                if (state.mode === "walk" && state.path.length) {
                    const target = state.path[0];
                    const dx = target.x - state.x, dy = target.y - state.y;
                    const dist = Math.hypot(dx, dy);
                    state.facing = target.facing;
                    if (dist < speed * dt) {
                        state.x = target.x; state.y = target.y;
                        state.path.shift();
                        if (!state.path.length) {
                            state.mode = state.arriveMode || "stand";
                        }
                    } else {
                        state.x += (dx / dist) * speed * dt;
                        state.y += (dy / dist) * speed * dt;
                    }
                }
            }
        }

        _statusOf(state, now) {
            if (state.failUntil > now) return { kind: "fail", color: C.red };
            if (state.celebrateUntil > now) return { kind: "celebrate", color: C.green };
            switch (state.status) {
                case "WORKING": return { kind: "work", color: C.cyan };
                case "THINKING": return { kind: "think", color: C.violet };
                case "VERIFYING": return { kind: "verify", color: C.amber };
                case "QUEUED": return { kind: "queued", color: C.amber };
                case "BLOCKED": return { kind: "blocked", color: C.red };
                default: return { kind: "idle", color: null };
            }
        }

        // ------------------------------------------------- static map ------
        _tile(ctx, tx, ty, colA, colB) {
            const px = tx * T, py = ty * T;
            const alt = (tx + ty) % 2 === 0;
            ctx.fillStyle = alt ? colA : colB;
            ctx.fillRect(px, py, T, T);
        }

        _px(px, py, w, h, color) {
            this._sc.fillStyle = color;
            this._sc.fillRect(px, py, w, h);
        }

        _buildStaticLayer() {
            const off = document.createElement("canvas");
            off.width = W; off.height = H;
            const sc = off.getContext("2d");
            this._sc = sc;
            this.staticLayer = off;
            const px = (x, y, w, h, color) => { sc.fillStyle = color; sc.fillRect(x, y, w, h); };
            const tile = (tx, ty, a, b) => {
                px(tx * T, ty * T, T, T, (tx + ty) % 2 === 0 ? a : b);
            };

            // ---------- floor ----------
            // Wood dev-room (left) and open carpet (right), lobby wood row.
            for (let ty = 2; ty <= 11; ty++) {
                for (let tx = 0; tx <= 13; tx++) tile(tx, ty, C.floorWoodLight, C.floorWoodDark);
                for (let tx = 14; tx < COLS; tx++) tile(tx, ty, C.floorCarpetA, C.floorCarpetB);
            }
            for (let ty = 12; ty < ROWS; ty++) {
                for (let tx = 0; tx < COLS; tx++) tile(tx, ty, C.floorWoodLight, C.floorWoodDark);
            }
            // Wall boundary between the two floor zones.
            px(14 * T, 2 * T, 2, 10 * T, C.wallDark);
            // Rug accent ring on the carpet.
            px(16 * T, 9 * T, 64, 12, C.rugA);
            px(17 * T, 9 * T + 3, 46, 6, C.rugB);

            // ---------- back wall (rows 0-1) ----------
            px(0, 0, W, T, C.wallTop);
            px(0, T, W, T, C.wall);
            for (let tx = 0; tx < COLS; tx++) px(tx * T, 2 * T - 3, T, 3, C.skirting);

            // windows with blinds and city glow
            const windows = [2, 8, 19, 25];
            for (const wx of windows) {
                const x = wx * T;
                px(x, 2, 2 * T + 4, 13, C.monitorFrame);
                px(x + 3, 4, 2 * T - 2, 8, C.glassDark);
                px(x + 3, 4, 2 * T - 2, 3, C.glass);
                // Original skyline silhouettes: the office looks out onto a
                // city, while the animated overlay adds weather and light.
                const buildings = [[0, 5, 4], [5, 3, 5], [11, 6, 4], [16, 2, 5], [22, 4, 4]];
                for (const [bx, by, bh] of buildings) {
                    px(x + 3 + bx, 12 - bh, 4, bh, "#31566b");
                    px(x + 4 + bx, 13 - bh, 1, 1, "#ffd166");
                }
                for (let b = 0; b < 4; b++) px(x + 3, 4 + b * 2, 2 * T - 2, 1, "#6fa9bd");
                px(x + 1, 15, 2 * T + 4, 2, C.wallDark);
            }
            // sign: F.R.I.D.A.Y. HQ
            px(13 * T + 4, 4, 4 * T + 8, 10, C.monitorFrame);
            px(13 * T + 6, 6, 4 * T + 4, 6, C.screenDim);
            sc.fillStyle = C.cyan;
            sc.font = "6px 'Courier New', monospace";
            sc.textAlign = "center";
            sc.textBaseline = "middle";
            sc.fillText("F.R.I.D.A.Y.", 15 * T + 8, 9);

            // ---------- desks + wall-side monitors (draw monitors facing south) ----------
            for (const id of DESK_IDS) {
                const d = DESKS[id];
                const dx = d.x * T, dy = d.y * T;
                // desk
                px(dx, dy, 2 * T + 4, 10, C.deskTop);
                px(dx, dy + 10, 2 * T + 4, 3, C.deskSide);
                px(dx + 1, dy + 13, 3, 4, C.deskLeg);
                px(dx + 2 * T - 1, dy + 13, 3, 4, C.deskLeg);
                // desk-lamp base (right end)
                px(dx + 2 * T + 1, dy + 2, 2, 6, C.metalDark);
                px(dx + 2 * T, dy, 4, 2, C.lampOff);
                // monitor (back side toward the wall, screen toward the agent)
                px(dx + 2, dy - 6, 14, 12, C.monitorFrame);
                px(dx + 4, dy - 4, 10, 8, C.monitorScreen);
                px(dx + 6, dy + 6, 6, 2, C.metalDark);
                // keyboard
                px(dx + 3, dy + 7, 11, 2, C.metalDark);
                px(dx + 4, dy + 7, 9, 1, "#6b7c8f");
                // chair (in front of the desk, facing north)
                const cxx = dx + T - 6, cyy = dy + 14;
                px(cxx, cyy, 12, 2, C.chairLeg);
                px(cxx + 2, cyy - 2, 10, 2, C.chair);
                px(cxx, cyy + 2, 2, 5, C.chairLeg);
                px(cxx + 10, cyy + 2, 2, 5, C.chairLeg);
                // subtle floor shadow for the chair
                px(cxx - 1, cyy + 7, 14, 2, C.shadow);
            }

            // ---------- meeting table (carpet zone, cols 22-25 rows 3-4) ----------
            px(22 * T, 3 * T, 4 * T, 2 * T, C.deskTop);
            px(22 * T, 3 * T + 2 * T - 2, 4 * T, 2, C.deskSide);
            px(22 * T + 4, 3 * T + 2 * T, 4, 4, C.deskLeg);
            px(25 * T + 10, 3 * T + 2 * T, 4, 4, C.deskLeg);
            // chairs above the table
            px(23 * T, 3 * T + 6, 8, 2, C.chairLeg);
            px(24 * T + 8, 3 * T + 6, 8, 2, C.chairLeg);
            px(23 * T, 4 * T + 20, 8, 2, C.chairLeg);
            px(24 * T + 8, 4 * T + 20, 8, 2, C.chairLeg);

            // ---------- bookshelf (against back wall, cols 0-1) ----------
            px(T - 4, 6, 2 * T + 4, 20, C.shelf);
            px(T - 2, 8, 2 * T, 2, C.shelfDark);
            px(T - 2, 13, 2 * T, 2, C.shelfDark);
            px(T - 2, 18, 2 * T, 2, C.shelfDark);
            px(T - 1, 7, 10, 4, C.bookA); px(T + 10, 7, 6, 4, C.bookB);
            px(T - 1, 12, 6, 4, C.bookC); px(T + 6, 12, 10, 4, C.bookD);
            px(T - 1, 17, 10, 4, C.bookB); px(T + 10, 17, 6, 4, C.bookA);

            // ---------- filing cabinet ----------
            {
                const x = 27 * T, y = 2 * T;
                px(x, y, 2 * T, 14, C.metal);
                px(x + 2, y + 3, 2 * T - 4, 3, C.metalDark);
                px(x + 2, y + 8, 2 * T - 4, 3, C.metalDark);
                px(x + 2 * T - 5, y + 4, 3, 1, C.white);
                px(x + 2 * T - 5, y + 9, 3, 1, C.white);
            }

            // ---------- water cooler ----------
            {
                const x = 26 * T + 6, y = 6 * T;
                px(x, y, 8, 14, C.metalDark);
                px(x + 1, y - 6, 6, 6, C.glass);
                px(x + 1, y - 6, 6, 3, "#b7e6f2");
            }

            // ---------- plants ----------
            const plants = [[1, 6], [13, 2], [17, 2], [28, 12], [12, 13]];
            for (const [tx, ty] of plants) {
                const x = tx * T + 2, y = ty * T + 2;
                px(x + 1, y + 6, 8, 6, C.pot);
                px(x + 1, y + 6, 8, 2, C.potDark);
                px(x + 3, y + 1, 4, 5, C.plant);
                px(x + 1, y + 3, 3, 3, C.plantDark);
                px(x + 6, y + 2, 3, 4, C.plantDark);
                px(x + 2, y, 2, 2, C.plantDark);
            }

            // ---------- lobby: door + mat ----------
            {
                const x = 14 * T, y = 15 * T;
                px(x, y + 2, 2 * T, 12, C.wallDark);
                px(x + 2, y + 4, 2 * T - 4, 10, "#0f1a28");
                px(x + 2, y + 4, 2 * T - 4, 10, "rgba(0, 240, 255, 0.06)");
                // entrance mat
                px(x - 6, y - 12, 2 * T + 12, 10, C.rugA);
                px(x - 4, y - 10, 2 * T + 8, 6, C.rugB);
            }

            // ---------- coffee corner ----------
            {
                const x = 2 * T, y = 13 * T;
                px(x, y, 10, 12, C.metal);
                px(x + 2, y + 2, 6, 3, C.dark);
                px(x + 3, y + 6, 4, 2, C.amber);
                px(x + 1, y - 5, 8, 5, C.shelf);
            }

            // ---------- reception desk ----------
            {
                const x = 7 * T, y = 14 * T;
                px(x, y, 3 * T, 10, C.deskTop);
                px(x, y + 10, 3 * T, 3, C.deskSide);
                px(x + 4, y + 13, 4, 5, C.deskLeg);
                px(x + 3 * T - 8, y + 13, 4, 5, C.deskLeg);
            }

            // ---------- ceiling lights ----------
            for (const lx of [4, 12, 21, 27]) {
                px(lx * T, 2, T * 2 - 4, 2, C.lampGlow ? "#cfeef7" : "#cfeef7");
            }

            // soft vignette
            const grad = sc.createRadialGradient(W / 2, H / 2, H * 0.35, W / 2, H / 2, H * 0.9);
            grad.addColorStop(0, "rgba(0,0,0,0)");
            grad.addColorStop(1, "rgba(2,6,14,0.55)");
            sc.fillStyle = grad;
            sc.fillRect(0, 0, W, H);
            this._drawRoomDecor(sc);
        }

        _drawRoomDecor(sc) {
            const room = this.room || "operations";
            const label = room.toUpperCase() + " // ACTIVE ROOM";
            sc.fillStyle = "rgba(4, 12, 22, .88)";
            sc.fillRect(8, 25, W - 16, 12);
            sc.strokeStyle = "rgba(0, 240, 255, .55)";
            sc.strokeRect(8.5, 25.5, W - 17, 11);
            sc.fillStyle = C.cyan;
            sc.font = "6px 'Courier New', monospace";
            sc.textAlign = "left";
            sc.textBaseline = "middle";
            sc.fillText(label, 14, 31);
            const px = (x, y, w, h, color) => { sc.fillStyle = color; sc.fillRect(x, y, w, h); };
            if (room === "lounge") {
                px(5 * T, 9 * T, 5 * T, 10, "#8e3e72"); px(5 * T, 9 * T + 10, 5 * T, 3, "#5d2b4e");
                px(16 * T, 9 * T, 5 * T, 10, "#8e3e72"); px(16 * T, 9 * T + 10, 5 * T, 3, "#5d2b4e");
                px(11 * T, 10 * T, 5 * T, 2 * T, "#6d4c39"); px(11 * T, 12 * T - 2, 5 * T, 2, C.deskSide);
            } else if (room === "research") {
                px(2 * T, 4 * T, 8 * T, 2, C.metalDark); px(2 * T, 6 * T, 8 * T, 5, "#214b58");
                px(3 * T, 7 * T, 2, 2, C.cyan); px(5 * T, 8 * T, 5 * T, 1, C.white); px(5 * T, 9 * T, 3 * T, 1, C.violet);
                px(18 * T, 10 * T, 7 * T, 2, C.shelf); px(18 * T, 12 * T - 2, 7 * T, 2, C.shelfDark);
            } else if (room === "collaboration") {
                px(19 * T, 6 * T, 9 * T, 2, C.monitorFrame); px(20 * T, 6 * T + 3, 7 * T, 3, C.screenDim);
                px(20 * T, 10 * T, 7 * T, 2 * T, C.deskTop); px(20 * T, 12 * T - 2, 7 * T, 2, C.deskSide);
            } else if (room === "creative") {
                px(2 * T, 5 * T, 8 * T, 5, "#5a3f55"); px(3 * T, 6 * T, 2, 2, C.amber); px(6 * T, 6 * T, 3, 2, C.cyan);
                px(18 * T, 5 * T, 8 * T, 5, "#344a62"); px(19 * T, 6 * T, 6 * T, 1, C.white); px(20 * T, 8 * T, 4 * T, 1, C.violet);
            } else if (room === "engineering") {
                for (let i = 0; i < 3; i++) { px((2 + i * 4) * T, 5 * T, 3 * T, 6 * T, C.metalDark); px((2 + i * 4) * T + 4, 5 * T + 4, 2, 2, C.cyan); px((2 + i * 4) * T + 4, 5 * T + 12, 2, 2, C.green); }
                px(18 * T, 12 * T, 9 * T, 2, C.monitorFrame); px(19 * T, 12 * T + 3, 7 * T, 2, C.screenDim);
            } else if (room === "rest") {
                px(3 * T, 8 * T, 5 * T, 10, "#385d74"); px(3 * T, 8 * T + 10, 5 * T, 3, "#254357");
                px(10 * T, 8 * T, 5 * T, 10, "#385d74"); px(10 * T, 8 * T + 10, 5 * T, 3, "#254357");
            } else if (room === "command") {
                px(10 * T, 5 * T, 12 * T, 2, C.monitorFrame); px(11 * T, 5 * T + 3, 10 * T, 4, C.screenDim);
                px(14 * T, 8 * T, 4 * T, 2, C.cyan); px(15 * T, 8 * T + 3, 2 * T, 1, C.white);
            }
        }

        // ------------------------------------------------- sprites ---------
        _drawCharacter(sc, state, now) {
            const st = this._statusOf(state, now);
            const def = DESKS[state.id] || { shirt: C.cyan };
            const x = Math.round(state.x), y = Math.round(state.y);
            const bob = Math.sin(now / 300 + state.bobSeed) > 0.5 ? 0 : 1;
            const shirt = /^#[0-9a-f]{3,8}$/i.test(state.outfit) ? state.outfit : def.shirt;
            const skin = /^#[0-9a-f]{3,8}$/i.test(state.skin) ? state.skin : C.skin;
            const hair = /^#[0-9a-f]{3,8}$/i.test(state.hair) ? state.hair : (["#2c2440", "#3a2a1e", "#133245", "#241a12", "#243b53", "#40301f"][Math.max(0, DESK_IDS.indexOf(state.id)) % 6] || "#241a12");
            const gender = ["feminine", "masculine", "androgynous"].includes(state.gender) ? state.gender : "unspecified";
            const px = (rx, ry, w, h, color) => { sc.fillStyle = color; sc.fillRect(x + rx, y + ry, w, h); };

            // shadow
            px(-6, 3, 12, 2, C.shadow);

            if (state.mode === "sit") {
                // seated sprite: shorter, facing up (toward the monitor)
                const yy = -10 + bob;
                px(-4, yy + 6, 8, 5, shirt);          // torso
                px(-4, yy + 10, 2, 3, "#39304a");      // seat overlap
                px(-3, yy + 2, 6, 4, skin);             // head (back view)
                px(-3, yy, 6, 3, hair);
                if (gender === "feminine") { px(-4, yy + 1, 1, 5, hair); px(3, yy + 1, 1, 5, hair); }
                if (gender === "androgynous") { px(3, yy - 1, 2, 2, C.cyan); }
                if (st.kind === "work") {
                    // typing: alternating hands on the desk edge
                    const hand = Math.floor(now / 130) % 2 === 0;
                    px(hand ? 3 : -5, yy + 7, 2, 2, skin);
                    px(hand ? -5 : 3, yy + 6, 2, 2, skin);
                } else if (st.kind === "think") {
                    px(-4, yy + 6, 1, 3, skin); px(3, yy + 6, 1, 3, skin);
                }
            } else {
                // standing / walking sprite
                const walking = state.mode === "walk";
                const step = walking ? Math.floor(now / 110) % 2 : 0;
                const yy = -13 + (walking && step ? 1 : bob);
                // legs
                px(-4, 0, 3, 4, "#2b3b4e");
                px(1, 0, 3, 4, "#2b3b4e");
                if (walking) {
                    if (step) { px(-4, 0, 3, 5, "#2b3b4e"); px(1, 1, 3, 4, "#2b3b4e"); }
                    else { px(-4, 1, 3, 4, "#2b3b4e"); px(1, 0, 3, 5, "#2b3b4e"); }
                }
                // torso
                px(-4, yy + 3, 8, 7, shirt);
                px(-4, yy + 9, 8, 1, shirt);
                // arms
                if (st.kind === "celebrate") {
                    const up = Math.floor(now / 160) % 2 === 0 ? 0 : 2;
                    px(-6, yy - 2 + up, 2, 6, shirt);
                    px(4, yy - 2 + up, 2, 6, shirt);
                } else {
                    px(-6, yy + 4, 2, 5, shirt);
                    px(4, yy + 4, 2, 5, shirt);
                    px(-6, yy + 8, 2, 2, skin);
                    px(4, yy + 8, 2, 2, skin);
                }
                // head
                px(-3, yy + 1, 6, 4, skin);
                px(-3, yy - 2, 6, 3, hair);
                if (gender === "feminine") { px(-4, yy - 1, 1, 6, hair); px(3, yy - 1, 1, 6, hair); }
                if (gender === "androgynous") { px(3, yy - 3, 2, 2, C.cyan); }
                // face depends on direction
                if (state.facing === "down") {
                    px(-2, yy + 2, 1, 1, "#1c2a3a"); px(1, yy + 2, 1, 1, "#1c2a3a");
                } else if (state.facing === "left" || state.facing === "right") {
                    const fx = state.facing === "left" ? -2 : 1;
                    px(fx, yy + 2, 1, 1, "#1c2a3a");
                    px(fx, yy + 2, 0, 0, "#1c2a3a");
                }
            }

            // --- status decorations (only when the backend justifies them) ---
            if (st.kind === "fail" || st.kind === "blocked" || st.kind === "queued") {
                const bx = state.mode === "sit" ? 6 : 7;
                this._badge(sc, x + bx, y - 12, st.kind === "fail" || st.kind === "blocked" ? "!" : "…", C.red);
            } else if (st.kind === "celebrate") {
                // confetti
                for (let i = 0; i < 5; i++) {
                    const fx = x - 6 + ((i * 7 + Math.floor(now / 90)) % 14);
                    const fy = y - 14 - ((i * 5 + Math.floor(now / 60)) % 12);
                    sc.fillStyle = [C.cyan, C.amber, C.green, C.violet][i % 4];
                    sc.fillRect(fx, fy, 2, 2);
                }
            } else if (st.kind === "think") {
                this._badge(sc, x + 8, y - 14, "?", C.violet);
            } else if (st.kind === "verify") {
                this._badge(sc, x + 8, y - 14, "✓", C.amber);
            }
        }

        _badge(sc, x, y, glyph, color) {
            sc.fillStyle = C.dark;
            sc.fillRect(x, y, 7, 8);
            sc.fillStyle = color;
            sc.fillRect(x + 1, y + 1, 5, 6);
            sc.fillStyle = C.dark;
            sc.font = "6px 'Courier New', monospace";
            sc.textAlign = "center";
            sc.textBaseline = "middle";
            sc.fillText(glyph, x + 3.5, y + 4.5);
        }

        _bubble(sc, x, y, text, color, now) {
            if (!text) return;
            const max = 24;
            const scroll = Math.floor(now / 220) % Math.max(1, text.length);
            const shown = text.length <= max ? text : text.slice(scroll, scroll + max);
            const width = shown.length * 4 + 6;
            const bx = clamp(x - width / 2, 4, W - width - 4);
            const by = clamp(y - 26, 6, H - 14);
            sc.fillStyle = C.dark;
            sc.fillRect(bx - 1, by - 1, width + 2, 11);
            sc.fillRect(x - 1, by + 10, 3, 3);
            sc.fillStyle = "#0d1a26";
            sc.fillRect(bx, by, width, 9);
            sc.fillStyle = color;
            sc.font = "6px 'Courier New', monospace";
            sc.textAlign = "left";
            sc.textBaseline = "middle";
            sc.fillText(shown, bx + 3, by + 5);
        }

        // ------------------------------------------------- draw ------------
        _draw(now) {
            const sc = this.cx;
            sc.imageSmoothingEnabled = false;
            sc.clearRect(0, 0, W, H);
            if (this.staticLayer) sc.drawImage(this.staticLayer, 0, 0);
            this._drawLayoutObjects(sc);
            this._drawDaylight(sc, now);

            // lamp glow for occupied worker slots (real active_workers)
            // (drawn implicitly: each desk lamp lights only while its agent
            // reports WORKING/THINKING/VERIFYING from the real roster)
            // draw character order by y for pseudo-depth
            const order = this.agents.slice().sort((a, b) => {
                const sa = this.box[a.id], sb = this.box[b.id];
                return (sa ? sa.y : 0) - (sb ? sb.y : 0);
            });

            for (const agent of order) {
                const state = this.box[agent.id];
                if (!state) continue;
                if (this.room !== "operations" && state.room !== this.room) continue;
                const st = this._statusOf(state, now);

                // desk lamp lit while that agent truly works
                const d = DESKS[agent.id];
                if (d && (st.kind === "work" || st.kind === "think" || st.kind === "verify")) {
                    sc.fillStyle = C.lampOn;
                    sc.fillRect(d.x * T + 2 * T, d.y * T, 4, 2);
                    sc.fillStyle = C.lampGlow;
                    sc.fillRect(d.x * T + 2 * T - 2, d.y * T - 1, 8, 4);
                    // animated monitor screen
                    sc.fillStyle = C.screenDim;
                    sc.fillRect(d.x * T + 4, d.y * T - 4, 10, 8);
                    sc.fillStyle = "rgba(0, 240, 255, 0.8)";
                    for (let line = 0; line < 3; line++) {
                        const wLine = 3 + ((line * 4 + Math.floor(now / 240)) % 7);
                        sc.fillRect(d.x * T + 5, d.y * T - 3 + line * 2, wLine, 1);
                    }
                }

                this._drawCharacter(sc, state, now);

                // selection highlight ring
                if (this.selected === agent.id) {
                    const pulse = Math.sin(now / 200) > 0 ? 1 : 0;
                    sc.strokeStyle = C.cyan;
                    sc.lineWidth = 1;
                    sc.strokeRect(state.x - 9.5 + pulse * 0.5, state.y - 16.5 + pulse * 0.5, 19 + (1 - pulse), 20 + (1 - pulse));
                    sc.fillStyle = C.cyan;
                    sc.font = "6px 'Courier New', monospace";
                    sc.textAlign = "center";
                    sc.fillText(agent.name, state.x, state.y + 12);
                }

                // activity bubble for real stage labels
                if (st.kind === "work" || st.kind === "think" || st.kind === "verify") {
                    this._bubble(sc, state.x, state.y - 12, state.stage || agent.capabilities || "", st.kind === "work" ? C.cyan : (st.kind === "think" ? C.violet : C.amber), now);
                } else if (st.kind === "celebrate") {
                    this._bubble(sc, state.x, state.y - 12, "task complete ✓", C.green, now);
                } else if (st.kind === "fail") {
                    this._bubble(sc, state.x, state.y - 12, "attention needed", C.red, now);
                } else if (st.kind === "queued") {
                    this._bubble(sc, state.x, state.y - 12, "waiting for a slot", C.amber, now);
                } else if (st.kind === "blocked") {
                    this._bubble(sc, state.x, state.y - 12, "blocked", C.red, now);
                }
            }
        }

        _drawLayoutObjects(sc) {
            const furniture = this.layout && Array.isArray(this.layout.furniture) ? this.layout.furniture : [];
            for (const item of furniture) {
                if (!item || item.type === "desk" && ["core-desk", "research-desk", "analysis-desk", "developer-desk", "document-desk", "verifier-desk"].includes(item.id)) continue;
                const x = Number(item.x || 0) * T, y = Number(item.y || 0) * T;
                if (item.type === "table" || item.type === "desk") {
                    sc.fillStyle = item.color || C.deskTop; sc.fillRect(x, y, 2 * T, 10);
                    sc.fillStyle = C.deskSide; sc.fillRect(x, y + 10, 2 * T, 3);
                    sc.fillStyle = C.deskLeg; sc.fillRect(x + 3, y + 13, 3, 4); sc.fillRect(x + 2 * T - 6, y + 13, 3, 4);
                } else if (item.type === "plant") {
                    sc.fillStyle = C.pot; sc.fillRect(x + 4, y + 8, 8, 6); sc.fillStyle = C.plant; sc.fillRect(x + 5, y + 1, 6, 8);
                } else {
                    sc.fillStyle = C.shelf; sc.fillRect(x, y, 2 * T, T); sc.fillStyle = C.bookB; sc.fillRect(x + 3, y + 3, 5, 7); sc.fillStyle = C.bookA; sc.fillRect(x + 11, y + 2, 4, 8);
                }
            }
        }

        _drawDaylight(sc, now) {
            const hour = new Date().getHours() + new Date().getMinutes() / 60;
            const night = hour < 6 || hour >= 19;
            const sky = night ? "rgba(13, 23, 58, .42)" : "rgba(255, 205, 120, .08)";
            sc.fillStyle = sky;
            for (const wx of [2, 8, 19, 25]) {
                const x = wx * T + 3, y = 4;
                sc.fillRect(x, y, 2 * T - 2, 8);
                if (!night) {
                    sc.fillStyle = "rgba(255, 220, 145, .10)";
                    sc.fillRect(x + 4, 12, 12, 5);
                    sc.fillStyle = sky;
                }
                const drift = Math.floor(now / 800) % 40;
                sc.fillStyle = night ? "rgba(170, 200, 255, .75)" : "rgba(245, 250, 255, .8)";
                sc.fillRect(x + ((drift + wx * 3) % 18), y + 1, 7, 2);
                sc.fillRect(x + ((drift + wx * 3 + 5) % 18), y, 5, 3);
                sc.fillStyle = sky;
            }
        }
    }

    window.OfficeScene = OfficeScene;
})();
