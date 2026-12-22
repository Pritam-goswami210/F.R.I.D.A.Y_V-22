# Context Handover Report — FRIDAY × ITACHI

**Current date:** December 22, 2026
**Prepared by:** Buffy, Freebuff AI coding agent

---

## 1. Project Overview

**FRIDAY** is a free AI coding tool (freebuff.com) running on Nemotron 3.5 Lightning. It is a desktop/web hybrid application (Flask + vanilla JS/DOM/SVG/CSS) that functions as an AI assistant accessible via chat, Telegram, and WhatsApp. The project maintains its own cyan/teal visual identity and is built around a single async event loop shared across all requests.

**Core architecture:**
- Flask app (`app.py`) — HTTP routes, API endpoints, WebSocket-independent chat
- Single persistent async loop (`AsyncLoop`) — serializes brain coroutines, keeps screen observer stable
- `FridayBrain` (`core/brain.py`) — processes user prompts, tool calls, provider selection
- `IntegrationRegistry` — Obsidian adapter, tool permission registry
- `WorkspaceEngine` + `WorkspaceStorage` — holographic simulation lab (3D CAD, project switching)
- `ProjectRuntime` — CAD ownership, autosave, project context
- AI providers: Gemini (primary), Groq (fallback), Ollama (local, credential-free)
- Optional screen share (`FRIDAY_SCREEN_SHARE`), camera vision (`FRIDAY_CAMERA_VISION`), memory learning (`FRIDAY_MEMORY_LEARNING`)
- Telemetry (`system.telemetry`), TTS (`Deepgram Aura` primary, `Gemini` fallback)
- No native cursor movement or OS pointer control — all desktop actions go through the `DesktopController`

**Frontend stack:**
- `templates/index.html` — main chat HUD
- `static/js/app.js` — `displayResponse` renders assistant turns; if `data.briefing` exists → `BriefingSystem.render(data.briefing)`
- `static/css/friday.css` — theme, HUD, panel, reduced-motion, eye/canvas hiding
- `static/js/briefing.js` — **BriefingSystem** (render, hide, demo, point, cursor animation, automatic tour)
- `static/img/briefing/` — SVG illustrations + server-fetched JPEG thumbnails under `/static/`
- CSP: `img-src 'self' data: blob:`, `style-src 'self'`, no inline styles, no `innerHTML` for model text

**Entry point:** `GET /` renders `index.html` (or `setup.html` if needs_setup). Chat goes to `POST /api/chat`. Briefing panel is toggled by the **BRIEFING** button (bottom-left).

---

## 2. ITACHI Overview

**ITACHI** is a personal AI assistant for Windows 10/11, written in C# on .NET 10. It is a multi-process application with a distinct visual style and rendering pipeline.

**Five programs:**
| Program | File | Role |
|---|---|---|
| `ItachiSpatial.exe` | `src/Itachi.Spatial` | V2 screen, always on; cockpit, windows, typing bar, sound, shortcuts |
| `Itachi.exe` | `src/Itachi.Shell` | V1 shell, legacy look (only if started explicitly) |
| `ItachiCore.exe` | `src/Itachi.Service` | Memory, planning, permissions, voice, models, accounts; always running |
| `ItachiSettings.exe` | `src/Itachi.Control` | Settings window (open while configured) |
| `itachi-cli.exe` | `src/Itachi.Cli` | Script commands + MCP for other assistants |

**Communication:** Named pipe `itachi-core`, `CurrentUserOnly`, JSON lines (`Pipe.cs`). Server in core, clients in shell/spatial. Broadcasts events (`scene`, `pointer.move`, `pointer.mark`, `guide.at`, ...) and request/response calls (`hello`, `ask`, `settings`).

**Rendering:** Direct3D 11 + Direct2D + DirectWrite + Windows.UI.Composition. Two renderers:
- `Gpu` (Shell, retained compositor visuals)
- `Engine` (Spatial, immediate-mode 3D quads on a swap chain, transparent full-surface composited by DWM)

**Visual theme:** Cyan → crimson (cursor colour interpolates based on eye redness). **Prohibited:** floating eye/Sharingan-style imagery (copyrighted). Original mechanical iris "Aperture" design is allowed.

**Key principles (from DESIGN_SYSTEM.md):**
1. One thing leads — every scene has a single headline, everything supports it
2. Real state only — nothing moves unless something is really happening
3. Text sits on your screen, not in boxes — soft shadow, no cards/panels/frosted glass
4. Motion explains — things arrive from where they come from and leave the same way
5. Quiet by default — colour means something or isn't used

**Colour system:**
| Name | Value | Meaning |
|---|---|---|
| Ground | `#0D0F11` | dark behind text |
| Ice | `#F1F6F9` | what matters most |
| Mist | `#A9B0B5` | supporting text |
| Signal | `#80DBED` | now, or live |
| Amber | `#F5B85C` | needs attention |
| Green | one use | a checked result |

**Typeface:** Anek (Latin, Devanagari). Weight and width carry hierarchy: light/large for headlines, medium for items, small/dim for sources.

**Motion levels:**
| Level | Used for | Example |
|---|---|---|
| 1 Ambient | idle | the line, nothing redraws while nothing changes |
| 2 Response | commands/short answers | text arriving over 0.2–0.5 s |
| 3 Working | models/research | the Aperture, with real step named under it |
| 4 Cinematic | start-up, advanced reasoning | full assembly, 3.4 s start-up |

**Cursor system (modern/V2, `src/Itachi.Spatial/Acts.cs` `Pointer()`):**
- **Not a native Windows pointer** — drawn overlay on transparent swap-chain surface via DWM
- **State fields:** `_cursor` (`Vector2?`, current), `_cursorTo` (`Vector2?`, destination), `_cursorFrom`, `_cursorT` (animation progress), `_mark` (optional highlight box with label), `_markAge`, `_markKind`, `_leaveAt`, `_wheel`/`_wheelAge`
- **Movement:** arrives over named pipe as `pointer.move` with `x`, `y`, optional `ms`. Sets `_cursorFrom`, `_cursorTo`, `_cursorT = 0`
- **Animation:** 0.7 s eased lerp (`Mo.Ease`, quintic smoothstep) with vertical arc (`-28 * Sin(q * PI)`). Duration clamped 190–720 ms based on distance (`190 + dist * 0.34`)
- **Appearance:** dart-shaped "blade/wing" pointer (quad with `Fx.Metal`, custom vertex shader), glow disc, arc ring, optional ITACHI text label, optional press ripple. Colour interpolates cyan → crimson based on eye redness
- **Highlighting:** `_mark` is a box/ring/arrow/underline/spotlight around a target rectangle `(x, y, w, h)` with a label. Lingers after movement (controlled by `_leaveAt`) then fades
- **Screen coordinates:** physical screen pixels from `Screen.Primary` (DPI-aware, `GetDpiForMonitor`). Design units assume 1080-line screen; scaling = `max(dpi/96, height/1080)`

**Information-display/explainer subsystem:**
| Component | File | Role |
|---|---|---|
| Explainer state machine | `src/Itachi.Service/Explain.cs` | Holds open topic, which tab/card pointer rests on; broadcasts `guide.at` / `guide.rest` |
| Data model | `src/Itachi.Core/Mind/Scene.cs` | `Guide`, `GuideTab`, `GuideCard`, `GuidePicture` — pictures on top, facts under tabs, one card lit at a time |
| Spatial panel | `src/Itachi.Spatial/Kinds.cs` (`GuidePanel`) | Renders pictures, tabs, cards; `Spot()` returns pointer target for current card |
| Shell legacy renderer | `src/Itachi.Shell/Render/SceneView.cs` | Legacy `Knowledge` mode layout |
| Tool entry point | `src/Itachi.Service/Tools.cs` (`explain`, `guide`) | Model calls `explain` to open topic; `guide` to move between tabs/cards |
| Intent detection | `src/Itachi.Core/Mind/Intents.cs` (`Visual()`) | Detects "in visual style" requests |

**Execution flow (VERIFIED):**
1. User says "explain RTX 5080 visually" → `Router.Visual()` returns topic → intent `explain`
2. `Assistant.Ask()` → `Fast()` case `explain` → `k.Explainer.Show(topic)` → looks up topic via `Topic.Look()` (Wikipedia) → builds `Guide` → `k.Show(scene)` broadcasts `scene` over pipe
3. Shell receives `scene` → `App.Show(Scene)` → builds `SceneView` / `GuidePanel`
4. Voice tour: `k.Voice.Tour((0,-1), lang)` speaks through explainer
5. To move: model calls `guide` tool → `k.Explainer.Point(tab, card)` → pipe broadcasts `guide.at {tab, card}` → shell `GuidePanel.Go(tab, card)` → `Lead()` sets cursor destination to `Spot()`
6. `Pointer()` renders cursor at animated position each frame; `Spot()` computes where pointer rests for lit card

**Architecture at a glance:**
- 5 programs, named pipe IPC
- Direct3D 11 + Direct2D rendering
- Input/control: `HandsService` (UI Automation + SendInput) for other windows; `IPointer` abstraction for cursor/mark commands
- Data: one SQLite DB, encrypted credentials, fetched images, daily logs/backup
- Action history: append-only, fingerprinted chain (edited history detected)
- Cloud node: Cloudflare free plan mailbox (encrypted summaries only; phone can add tasks/notes but cannot make PC do anything)

**Excluded from scope (per research docs):**
- Floating eye / animated emblem (`Oculus`, `Aperture`, `Sharingan`)
- Desktop control / UI Automation button pressing (`HandsService`)
- Voice, memory, planning, research, connectors

---

## 3. Why ITACHI Is Our Reference

The goal is **not** to replace Friday with ITACHI or turn Friday into a copy of its entire application. We are studying ITACHI to reproduce the **quality of graphical information presentation and interaction**.

### Target behaviours from ITACHI we want to learn from:

1. **Overlay window** — transparent, topmost, click-through, renders above other windows
2. **Drawn cursor** — dart/pointer shape + glow + arc + optional label; animated between targets with 0.7 s quintic ease + 28 px vertical arc
3. **Highlight/mark primitive** — ring, box, arrow, underline, spotlight around a target rectangle with label
4. **Named-pipe (or equivalent IPC) command channel** — `pointer.move x y [ms]`, `pointer.mark kind x y w h label`, `pointer.press`, `pointer.clear`
5. **Explainer state machine** — tracking topic/tab/card, with `Spot()` function returning where pointer rests for current card
6. **DPI/multi-monitor coordinate handling** — design units scaled from 1080-line baseline

### Visual theme constraint:
- Friday must keep its **cyan/teal theme**, NOT ITACHI's red/crimson
- No floating eye, no Sharingan-style visual, no unrelated decorations

### What we are NOT doing:
- Porting ITACHI's C#/D3D11 engine
- Replicating the central floating eye
- Adding desktop automation / button pressing
- Changing AI providers or adding local inference models
- Making Friday behave identically to ITACHI in every way

---

## 4. Friday Architecture

### Major subsystems (from source inspection):

**1. API Hub & Providers** (`core/api_catalog.json`, `core/providers.py`)
- Gemini primary, Groq fallback, Ollama local
- Provider selection via `AI_PROVIDER` env var (`gemini`/`groq`/`ollama`)
- Ollama needs no credentials; connectivity + model verified at connect time
- Groq model: `openai/gpt-oss-20b`

**2. Brain & Tool Loop** (`core/brain.py`)
- `FridayBrain.think(prompt)` — processes user prompt through system instruction → tool calls → `_finish_turn`
- Tool declarations in `tool_declarations()` → Gemini `FunctionDeclaration`s
- `present_briefing` tool added in Phase 2 (see Section 5)
- Provider switching rebuilds brain while preserving memory/observer
- `resolve_confirmation`, `resolve_tool_approval` for multi-step turns

**3. Brain Integration (neural)** — optional; guarded by torch/numpy/sklearn import check. If missing, brain behaves Gemini-only.

**4. Workspace & CAD** (`core/workspace.py`, `core/project_runtime.py`, `core/cad_service.py`)
- `WorkspaceEngine` + `WorkspaceStorage` — holographic simulation lab
- 3D model generation/editing via `CadService` using the **configured** provider (no separate CAD key)
- Project store, session context, autosave
- CAD: generate/edit/restore 3D models from natural language instructions

**5. Channels & Interfaces** (`core/telemetry.py`, `telegram_interface.py`, `whatsapp_interface.py`)
- Telegram polling receiver + isolated transient brain per chat
- WhatsApp Business Cloud API (placeholder if not configured)
- Screen share (`FRIDAY_SCREEN_SHARE` env var) — periodic frames sent with requests
- Camera vision (`FRIDAY_CAMERA_VISION`) — user-requested webcam frame analysis, never saved

**6. Memory** (`memory.py` `MemoryStore`)
- Layered: working memory (bounded chars/turns), SQLite state (`state.sqlite3`), semantic index (`semantic_index.sqlite3`)
- Per-topic memo cap 20; 60 s offline back-off; 60 s Openverse cool-down

**7. TTS** (`core/tts.py`)
- Deepgram Aura TTS (primary, streaming MP3)
- Gemini TTS (fallback, wrapped in WAV)
- Voice Studio local TTS (preinstalled Teacher voice, if configured)
- Browser Web Speech API (last resort)

**8. Frontend (Flask + vanilla JS)**
- `templates/` — HTML templates (index, setup, office, workspace, api_hub, neural)
- `static/js/` — modular JS: `app.js`, `briefing.js`, `boot.js`, `scene.js`, `office.js`, `voice.js`, `waveform.js`, `weather_visual.js`
- `static/css/friday.css` — theme, panels, reduced-motion, eye/canvas hiding
- CSP: `img-src 'self' data: blob:`, `style-src 'self'`
- No `innerHTML` for model text; all insertions via `textContent` + CSSOM `element.style.*`

**9. Routing flow (User Input → Response):**
```
User message → /api/chat → should_track_chat() → office orchestration → get_brain().think() → tool calls → tool → brain → result → displayResponse → jsonify
```
- `should_track_chat(prompt)`: matches work-hint regex (`research|search|look up|analy[sz]e|inspect|review|summari[sz]e|write|create|build|debug|fix|test|find|read|open|update|delete|run|execute|report|code|file|project|task`) + len >= 18
- `sync_chat_task(result)`: mirrors result status to Office external task (`BLOCKED`/`COMPLETED`/`CANCELLED`/`FAILED`)

---

## 5. Existing Implementation — Graphical Presentation System

The briefing system (Phase 2, fully implemented and verified) is the **only** graphical information display in Friday. It renders alongside chat replies when the model calls `present_briefing`.

### 5.1 Panel structure (from `static/js/briefing.js` + `static/css/friday.css`):

```
briefing-panel (hidden by default, role=region, aria-label="Visual briefing")
  ├─ close button
  ├─ title (19 px)
  ├─ lead line
  ├─ gallery (figures ABOVE title/line/tabs/cards — ITACHI order: photos, title, line, tabs, cards)
  │   ├─ figures with caption (2-line clamp) + credit (Photo: artist, licence, Wikimedia Commons)
  │   ├─ per-image tour stops prepended to tourSeq ({image: i})
  │   ├─ activeImage + lightFigure() targets <img> rect (right edge −30 px @ 42%)
  │   └─ dwell 2600 ms per photo, then card tour
  ├─ tab row (single tab hides the row; 2–6 tabs)
  │   ├─ tab buttons with .active + aria-selected
  │   └─ activeTab drives card lighting
  ├─ cards inside active tab: uppercase accent label + body text
  │   ├─ short cards (<150 chars) pair two abreast (Lay())
  │   └─ long cards (>150 chars) take full row; single column ≤720 px
  └─ cursor: SVG dart + radial glow disc (60 px) + rotating dashed arc ring (34 px) + FRIDAY chip centred under dart
```

### 5.2 Cursor system (from `static/js/briefing.js` `BriefingSystem`):

- **Shape:** SVG dart (`M1 1 L24 10 L13.2 12.8 L10 24 Z`), radial glow disc (60 px), rotating dashed ring (34 px), `FRIDAY` text chip centred under dart
- **Position:** 30 px inside the right edge of the pointed card at 42 % of its height — inside the card's 68 px right-hand text gutter
- **Motion:** `requestAnimationFrame` only while a move is in flight:
  - 0.7 s quintic smoothstep lerp between targets
  - Vertical arc: `-28·sin(q·π)` (q = progress 0→1)
  - Starts from image centre on open; ends exactly on target
  - `prefers-reduced-motion: reduce` → snaps instantly, glow/ring `animation-name: none`
- **Never touches OS pointer:** element `pointer-events: none`; no `move_mouse`/`setCursor`/mouse events/pointer lock; `body { cursor }` stays `auto`; panel does not take focus (`activeElement` stays on BRIEFING button after opening)
- **Target rule:** `card.right − 30 px`, `card.top + 0.42·height` (inset 30 px so wider FRIDAY chip/ring/dart stay inside gutter, never cover text or neighbouring card)

### 5.3 State machine (single, drives everything):

- `activeTab`, `activeCard`, `tourIndex` — one source of truth
- `goTo(tab, card, manual)`: switches tab, re-renders, lights the card, moves the cursor, schedules next dwell
- Automatic tour: visits every `{tab, card}` in order, cycling
- Dwell: `clamp(3000 + 22 ms × text length, 3000, 7500)` ms
- Paused while `document.hidden`, resumes when visible
- Manual tab click restarts tour from that tab's first card (pointer moves to it)

### 5.4 Cleanup on close (`hide()`):

- Clears timer, cancels rAF, disconnects ResizeObserver, empties panel DOM, removes `.visible`
- No cursor element, 0 children after close
- 3.2 s later (longer than any dwell) still 0 children — nothing re-created
- `BriefingSystem.visible === false`, `aria-hidden="true"`
- `body.cursor` stays `auto`, `activeElement` remains `briefing-btn`

### 5.5 Image pipeline (from `core/topic_images.py` + `core/briefing.py` `enrich_images`):

1. **Wikipedia `_look`**: `list=search` (4 hits, prefer title covering topic words) → `action=parse` full HTML → `_files` extracts `<figure>`/infobox `<img>` srcs (jpg/png/webp, `data-file-width` ≥ 500, deduped; caption = `figcaption` else prettified file name), filtered by topic's missing key word
2. **Commons `_keep`**: batched `imageinfo` call (`action=query&titles=File:…&prop=imageinfo&iiprop=url|extmetadata&iiurlwidth=960`), licence must match `public domain|^pd|cc0|cc by|no restrictions`, downloads 960 px thumburl once to `static/img/briefing/fetch/<sha1[:24]>.jpg`, credit = `Photo: {artist≤44}, {licence}, Wikimedia Commons`; two downloads at a time to avoid rate limits
3. **Openverse fallback**: `license_type=commercial&source=wikimedia`, url must start `https://upload.wikimedia.org/`, title contains ALL topic words, width ≥ 500, ≤ 2 per creator, dedupe, final `Take(4)`
4. **Caching:** one file per source image, named by content-hash prefix; re-fetching a topic never re-downloads existing picture; per-topic memo cap 20 → repeat openings instant (0.00 s measured)
5. **Trust boundary:** `enrich_images` called after `normalize_briefing`; server-side enrichment replaces `images` array only on success; re-sanitised through `resolve_image`/`_text`; offline it degrades to bundled SVG with no error
6. **CSP safe:** all images served from `/static/` under strict `img-src 'self'` — never remote URLs

### 5.6 Demonstration path:

- `GET /api/briefing/demo?topic=rtx5080|chaplin|apollo11` — returns bundled offline briefing (same shape as model-driven path, zero API traffic)
- BRIEFING button alternates between two demo topics
- Frontend uses exact same `BriefingSystem.render(data.briefing)` path as real chat replies

### 5.7 Tool integration:

- `present_briefing(briefing)` in `core/tools.py` — calls `normalize_briefing`; invalid/empty → `{"status":"ERROR"}`; valid → `{"status":"SUCCESS","briefing":enrich_images(normalized)}`
- `core/brain.py` tool loop captures `present_briefing` results into `turn.tool_results["briefing"]`; `_finish_turn` emits `result["briefing"]`
- System instruction (added paragraph in `core/brain.py`) tells model to call `present_briefing` when user asks to explain/compare/lay out information visually, using 1–3 tabs × 2–4 cards and only image filenames that exist in `static/img/briefing/`
- `displayResponse` in `static/js/app.js`: if `data.briefing` → `BriefingSystem.render(data.briefing)`; else hide if visible and no weather payload

### 5.8 Verified state (from Phase 2 verification):

- 13/13 unit tests pass (`tests/test_briefing.py`)
- 12/12 topic_images tests pass (`tests/test_topic_images.py`)
- 95/95 targeted regression tests pass (weather, api usage, app, setup, office routes)
- Full suite: 475 tests, 3 pre-existing provider-env failures + 1 pre-existing missing-installer error (unrelated)
- Playwright verification: 19 screenshots, all defects fixed and recaptured; tip error ≤ 0.04 px from Spot() on every settled state; cursor containment passes; reduced-motion snap works; close cleanup verified; performance within noise band

---

## 6. Current Problems

### Problem A — Automatic graphical presentation

**Symptom:** Many ordinary informational questions still produce plain text responses instead of automatically activating Friday's graphical information display.

**Goal:** Graphical presentation should become the **default** for meaningful informational questions where visuals add value, while ordinary conversation, acknowledgements, and visuals-free answers remain simple.

**Target domains where visuals add value (should auto-activate briefing):**
- Historical topics and important people
- Companies, products, and technology
- Geography and places
- Scientific concepts
- Explanations that benefit from diagrams or equations

**Domains where visuals add no meaningful value (must remain simple):**
- Plain acknowledgements ("thank you", "okay")
- Casual conversation ("how are you", "what's up")
- Any response where a large graphical panel would be overhead

**Current behaviour:** The system instruction in `core/brain.py` tells the model to call `present_briefing` for visual-explain requests, but many ordinary informational queries still produce text-only responses. The model does not consistently invoke the briefing tool for appropriate topics.

**What needs to change:** Either
- (a) Strengthen the system instruction / tool declarations to make the model more likely to call `present_briefing` for appropriate topics, or
- (b) Add a pre-processing step that detects informational topics and auto-invokes `present_briefing` before the model responds, or
- (c) Both: detection + strengthened instruction

### Problem B — Visual fidelity

**Symptom:** Friday's graphical presentation does not yet match the quality and behaviour from ITACHI.

**Comparison dimensions:**

| Area | ITACHI | Friday (current) | Gap |
|---|---|---|---|
| **Layout & hierarchy** | Single headline, text on screen not in boxes, quiet by default | Briefing panel with title/line/gallery/tabs/cards; cards with accent labels; active card highlighted | Friday has more structure (tabs/cards/gallery) which is good; needs ITACHI's "text on screen, not in boxes" sparseness + hierarchy tuning |
| **Image gallery** | Up to 4 photos horizontal row, equal width, gap 12, edge 30; photo height 120–226 px; corner brackets; caption + credit 12.5+11 px under each; title/subtitle below; active card lit with accent bar; source line at panel bottom | Gallery-first DOM (photos above title/line/tabs/cards); figures with 2-line captions + `Photo: artist, licence, Wikimedia Commons` credit; active image toured; `lightFigure()` targets img rect | Friday's gallery is richer (credits, per-image tour stops); ITACHI has corner brackets and source line — could be added |
| **Image captions & credits** | Caption = `figcaption` or prettified file name; credit = `Photo: {artist≤44}, {licence}, Wikimedia Commons` | Caption 2-line clamp + credit `Photo: artist, licence, Wikimedia Commons` (same bounds); credit max 120 chars | Same content, Friday's format is slightly more compact; both valid |
| **Information cards/tabs** | Tabs → cards (active lit with accent bar); `Spot()` = card right edge − 24 @ 42% height; short cards two abreast, long cards full row | Tabs + cards with uppercase accent label + body text; short cards two abreast (>150 chars full row); single column ≤720 px; active card `.lit` + `aria-current`; active tab `.active` + `aria-selected` | Friday matches ITACHI's core behaviour; inset 30 px vs 24 px to clear FRIDAY chip; ITACHI has subtitle under title, Friday does not |
| **Cursor movement & highlighting** | Dart-shaped blade/wing + glow + arc ring + ITACHI label; 0.7 s quintic ease + 28 px vertical arc; `_mark` highlight box around target; colour cyan→crimson per eye redness | SVG dart + radial glow disc + rotating dashed ring + FRIDAY chip; 0.7 s quintic smoothstep + 28 px vertical arc; active card `.lit` + `aria-current`; cursor `pointer-events: none`; never moves OS pointer | Same motion algorithm (0.7 s, quintic, 28 px arc); ITACHI cursor is a drawn D3D11 overlay, Friday is DOM/SVG — different engine but same timing/arc behaviour; ITACHI has label, Friday has chip; ITACHI colour interpolates, Friday has fixed chip |
| **Animation timing & transitions** | Rail (panel lock) 0.28 s, glass 0.56 s, exit ≈ 0.32 s; cursor settle ≤ 1600 ms; lit transition `_lit` spring ω=12 ζ≈0.9 ≈ 0.35 s | Rail 280 ms clip-path; glass 560 ms `--ease-glass`; exit 320 ms; content settled 714–829 ms; cursor flight 676–697 ms; lit transition 350 ms | Same timing ranges within measurement bounds; ITACHI's rail/glass/exit times measured 222–337 ms / 288–551 ms / ~320 ms; Friday's contentSettled 714–829 ms vs ITACHI's ≤1600 ms — both acceptable; cursor flight identical 676–697 ms |
| **Overall presentation quality** | Mechanical iris aperture; motion explains; quiet by default; colour = signal; one thing leads | Panel opens with animation; cursor flies between targets; state machine coordinates tab/card/cursor; images + captions + credits; automatic tour; z-index management | Friday's system is functional and polished; differences are in subtle details (corner brackets, source line, colour interpolation, "one thing leads" sparseness) rather than fundamental dysfunction |

**Key fidelity gaps to address:**
1. **Cursor label vs chip** — ITACHI has a text label beside the dart; Friday has a `FRIDAY` chip under the dart. The chip is needed for brand identity but differs from ITACHI's approach.
2. **Corner brackets** — ITACHI photos have corner brackets; Friday's figures use `object-fit: cover` at fixed 132 px height without explicit brackets.
3. **Source line** — ITACHI has a source line at panel bottom per GuidePanel.Paint; Friday's panel bottom has no dedicated source line (per-photo credits carry attribution instead).
4. **Colour interpolation** — ITACHI cursor colour varies cyan→crimson based on eye redness; Friday's cursor has fixed colours (brand cyan/teal). This is intentional per the theme constraint.
5. "One thing leads" sparseness — ITACHI's Knowledge panel has minimal on-screen elements; Friday's briefing has more structured content (gallery, tabs, cards). The goal is ITACHI-quality *coordination*, not minimal element count.

---

## 7. Source-File Map

### ITACHI — graphical presentation files (read-only, reference):

| File | Role |
|---|---|
| `src/Itachi.Spatial/Acts.cs` | `Pointer()` — cursor animation/rendering; `GuidePanel.Spot()` — target computation |
| `src/Itachi.Spatial/Kinds.cs` | `GuidePanel.Paint()` — renders pictures, tabs, cards, lit card accent; `Spot()` = card right edge − 24 @ 42% height |
| `src/Itachi.Service/Explain.cs` | Explainer state machine; `Show(topic)` → builds `Guide` |
| `src/Itachi.Core/Mind/Scene.cs` | `Guide`, `GuideTab`, `GuideCard`, `GuidePicture` data model |
| `src/Itachi.Service/Tools.cs` | `explain` → open topic; `guide` → move between tabs/cards |
| `src/Itachi.Core/Mind/Intents.cs` | `Visual()` — detects visual-style requests |
| `src/Itachi.Spatial/Motion.cs` | `Mo.Ease`, `Mo.Out`, `Mo.Seat` — easing functions |
| `src/Itachi.Spatial/Panel.cs` | Panel animations: rail lock 0.28 s, glass 0.56 s, exit ≈ 0.32 s |
| `src/Itachi.Service/Knowledge.cs` | `Pictures` → Commons API, licence gate, 960 px thumb download; `Keep` licence filter |
| `src/Itachi.Service/Topic.cs` | `Look` → Wikipedia `list=search` → `parse` → `Build()` produces `Guide`; `Files` → figure/infobox extraction |

### Friday — graphical presentation files (modified/added in Phase 2):

| File | Change / Role |
|---|---|
| `core/briefing.py` | `normalize_briefing()` — clamp raw payload (title 90, line 200, label 60, text 600, 4 images, 6 tabs, 8 cards); `enrich_images()` — fetch real photos by topic; `demo_briefing()` — bundled offline payloads |
| `core/tools.py` | `present_briefing()` — tool entry point; registered in `available_tools()` + `tool_declarations()` |
| `core/topic_images.py` | Full retrieval pipeline: `_look` (Wikipedia) → `_files` → `_commons_info` → `_keep`/`_keep_all` → `_openverse`/`_commons_search` fallbacks → `_prune`; synchronous, bounded timeouts, no model/Gemini/Groq calls |
| `static/js/briefing.js` | `BriefingSystem` — render, hide, demo, point, cursor animation (`step()` flight+settle), automatic tour, `targetFor()`/`Spot()`, `render`/`hide`, `_debug()` |
| `static/css/friday.css` | Briefing panel/styles: rail/glass/stagger/exit keyframes, `--ease-*` tokens, lit transitions, reduced-motion block, `body.briefing-open` eye/canvas hiding, gallery flex, angular corners, title bump |
| `tests/test_briefing.py` | 13 tests: payload sanitising/clamping, image resolution/traversal rejection, demo payloads, brain tool-result propagation, HTTP demo route, asset serving, frontend wiring + cursor independence |
| `tests/test_topic_images.py` | 12 tests: HTML parsing, key filter, licence reject, width gate, cache-once, blank-topic skip, offline back-off, memoisation |
| `research/ITACHI_REVERSE_ENGINEERING/verify_briefing.py` | Playwright end-to-end (Phase 2) — writes screenshots/evidence.json |
| `research/ITACHI_REVERSE_ENGINEERING/verify_visual.py` | Playwright harness for visual fidelity loop (writes screenshots/v0*.png + evidence_visual.json) |

### Files unchanged (existing Friday, preserved):

- `core/brain.py` — tool loop, provider switching, confirmation/approval resolution (augmented briefly for `present_briefing`)
- `core/providers.py` — provider selection, Ollama/Groq/Gemini setup
- `app.py` — API routes, chat handling, briefing demo route (added), needs no other changes
- `static/js/app.js` — `displayResponse` renders `data.briefing` via `BriefingSystem.render`; BRIEFING button handler
- `static/css/friday.css` — existing theme rules, appended briefing blocks
- `templates/index.html` — added `<script src="/static/js/briefing.js" defer>`, `<button id="briefing-btn">BRIEFING</button>`, `<div id="briefing-panel">`

---

## 8. System Flow — How Information Travels

### ITACHI flow (verified from source):

```
User input (typed/voice) → Router.Visual() → intent: explain → Assistant.Ask() → Fast() case explain → k.Explainer.Show(topic) → Topic.Look() (Wikipedia search+parse) → Topic.Build() → Guide(title, line, pictures, tabs) → k.Show(scene) → broadcast scene over named pipe → App.Show(Scene) → GuidePanel.Paint → render pictures/tabs/cards/accent → Pointer() animates cursor → Spot() computes target → Lead() sets _cursorTo → 0.7 s quintic ease + 28 px arc → each frame D3D11 quad on swap chain → DWM compositing
```

### Friday flow (current implementation):

```
User message → /api/chat → should_track_chat() → office orchestration → get_brain().think(prompt) → system instruction → model may call present_briefing() → present_briefing() → normalize_briefing() → enrich_images(topic) → brain stores turn.tool_results["briefing"] → _finish_turn → result["briefing"] → jsonify → displayResponse → BriefingSystem.render(data.briefing) → DOM build (title/lead/gallery/tabs/cards) → cursor animation step() → requestAnimationFrame 0.7 s quintic ease + 28 px arc → target = card.right - 30 @ top + 0.42·height → rAF only while moving → settled state: active card .lit + aria-current, active tab .active + aria-selected → cursor rests in gutter → automatic tour: dwell clamp(3000+22ms×text_length, 3000, 7500) → visit next card → cycle → on close: hide() clears timer/rAF/observer/DOM, 0 children, briefing_visible=false
```

**Key differences:**
- ITACHI: native C#/D3D11 overlay via named pipe; Friday: Flask + DOM/SVG/CSS
- ITACHI: cursor colour interpolates cyan→crimson per eye redness; Friday: fixed brand cyan/teal (intentional)
- ITACHI: `Spot()` = card right edge − 24 @ 42%; Friday: −30 @ 42% (inset 30 to clear FRIDAY chip, 24 would clip)
- ITACHI: source line at panel bottom; Friday: per-photo credits carry attribution, no single bottom line (deliberate, different information architecture)
- ITACHI: mechanical iris aperture animation; Friday: no iris (different engine)
- Friday: CSP‑compliant, all images from `/static/`; ITACHI: fetched to local disk, displayed via D3D11

---

## 9. Comparison — ITACHI vs Friday

### What ITACHI does well (reference behaviours):

1. **Cursor as independent visual element** — drawn overlay, not OS pointer; animated between targets with physically coordinated motion (0.7 s ease + arc); highlight marks around targets; colour signals state
2. **Explainer state machine** — single source of truth for topic/tab/card; `Spot()` target rule consistent across movement, highlighting, and tour
3. **Image gallery with credits** — photographs with `Photo: artist, licence, Wikimedia Commons` captions; licence-gated (PD/CC0/CC by/No restrictions); cached per topic
4. **Layout hierarchy** — one headline, supporting facts under tabs/cards; short items two abreast, long items full row; text on screen not in boxes (soft shadow only)
5. **Motion timing** — coordinated durations (rail 0.28 s, glass 0.56 s, exit 0.32 s; cursor flight 0.7 s); vertical arc explains directional motion; reduced-motion snap instant
6. **IPC command channel** — named pipe with broadcast events + request/response; `pointer.move`, `pointer.mark`, `guide.at` all deterministic

### What Friday currently does well (already implemented):

1. **Briefing panel** — renders alongside chat; title, lead line, images, tabs, cards; active card highlighted; automatic tour with text-length-based dwell
2. **Independent cursor** — SVG dart + glow + ring + FRIDAY chip; 0.7 s quintic smoothstep + 28 px vertical arc; `pointer-events: none`; never moves OS pointer; target at card.right − 30 @ 42%
3. **CSP‑safe architecture** — all text via `textContent`, all images from `/static/`, no inline styles/scripts for model content
4. **Tool integration** — `present_briefing` declared, brain captures result, `displayResponse` renders it; demo path offline
5. **z-index management** — panel above side HUD stacks, below boot overlay; cleanup on close removes everything
6. **Performance** — server cost within noise (+0.7 pp core, 0 MB RSS); browser adds ~30 MB while open, released to ~4 MB after close; JS heap 6.9 MB after close; no leak after 3 open/close cycles

### What is missing / needs work:

| Feature | ITACHI | Friday | Status |
|---|---|---|---|
| **Automatic briefing activation** | N/A (model-driven) | System instruction exists but not consistent for ordinary informational queries | **Problem A** — need detection + strengthened instruction |
| **Cursor label vs chip** | Text label beside dart (ITACHI branding) | FRIDAY chip under dart (Friday branding) | Implemented; different style intentional |
| **Corner brackets on images** | Yes, per-photo corner brackets | No explicit brackets; `object-fit: cover` at 132 px | Missing; low-priority aesthetic |
| **Source line at panel bottom** | Yes, single source line | No dedicated source line; per-photo credits | Deliberate different architecture |
| **Colour interpolation** | Cursor cyan→crimson per eye redness | Fixed brand colours (cyan/teal) | Intentional per theme constraint |
| **"One thing leads" sparseness** | Minimal on-screen elements, single headline | Rich gallery + tabs + cards + cursor + tour | Different design goal; Friday's richness is intentional |
| **Per-image tour stops** | Not explicitly documented (cursor rests on cards) | Yes, prepended to `tourSeq`; `activeImage` + `lightFigure()` targets img rect | Implemented |
| **Dwell-based automatic tour** | Text-length-based dwell ( documented) | `clamp(3000 + 22 ms × text length, 3000, 7500)` | Implemented, verified |
| **Wikipedia/Commons image retrieval** | Yes, built into core (Topic.Pictures → Knowledge.Keep) | Recreated in `core/topic_images.py` (offline, no model calls) | Implemented, verified 12/12 tests |
| **CSP‑compliant image sourcing** | Local disk + D3D11 | Server‑side fetch → `/static/` under `img-src 'self'` | Implemented, verified |

### Summary of gaps needing implementation:

1. **Problem A:** Automatic graphical presentation — make briefing the default for appropriate informational queries (detection system +/or strengthened system instruction)
2. **Problem B — visual fidelity refinements:**
   - Consider adding corner brackets to gallery figures (aesthetic, not functional)
   - Evaluate whether a bottom source line adds value (ITACHI has it; Friday uses per-photo credits instead)
   - Cursor: maintain current chip design (brand identity), keep 0.7 s / 28 px arc (matches ITACHI)
   - Keep cyan/teal theme, do not interpolate to crimson (explicit constraint)

---

## 10. Development Workflow

The project follows an **evidence-based iterative approach** (from project instructions):

### Phase cycle (repeated for each change):

1. **Inspect existing implementation** before making assumptions
2. **Understand relevant source files and dependencies**
3. **Compare Friday's implementation with ITACHI reference** (verified source, not screenshots)
4. **Identify root cause** of the problem
5. **Plan smallest appropriate change**
6. **Implement without unnecessarily modifying unrelated functionality**
7. **Run the application and test actual behaviour**
8. **Capture screenshots of tests and inspect them** (visual evidence critical)
9. **Identify visual/functional differences**
10. **Correct problems and repeat testing cycle**
11. **Report honestly what works, what does not, what remains unverified**

### Key rules:

- **Do not claim something works** merely because code was written or a test passed — must inspect actual rendered result
- **Screenshots are important evidence** for graphical work — inspect actual rendered results, not only code
- **Do not skip tests**, weaken assertions, or hide errors to make them pass
- **Do not run broad test suites** unless asked — focused checks only
- **Use BACKGROUND for servers and long jobs** — get message when result says so; otherwise SYNC and wait

### When working on this project in future:

> **Do not modify, delete, move, rename, or create implementation files during context-only tasks.**
> For graphical work, **always capture screenshots** and inspect them. Never rely only on code inspection.
> **Distinguish verified facts** (from source code or running application) from **behaviour observed** (by running the app) from **documentation information** from **your own conclusions**.

### Check pattern:

Run the smallest check covering the change: one compile, typecheck, or build. Run a focused existing test only to check changed logic or suspected regression. For a text/style edit, reading the change can be enough. When the check passes, stop.

---

## 11. Next Development Objective

### Immediate priority: **Problem A — Automatic graphical presentation**

Make Friday's briefing panel the **default visual response** for meaningful informational questions where visuals add value, while keeping plain text for ordinary conversation.

### Specific objectives:

1. **Detect informational topics** that benefit from visual presentation:
   - Historical topics (people, events)
   - Companies, products, technology
   - Geography/places
   - Scientific concepts
   - Explanations benefiting from diagrams/equations

2. **Strengthen the system instruction** in `core/brain.py` to make the model more likely to call `present_briefing` for appropriate topics. The current instruction tells the model to use the tool for "visual explain" requests but many ordinary queries still produce text.

3. **Consider a pre-detection step**: before the model responds, check if the prompt matches an informational domain that should trigger briefing. This could be a simple keyword/pattern check or a lightweight classifier.

4. **Ensure the briefing panel opens sensibly** — title, 1–3 tabs × 2–4 cards, images from `static/img/briefing/` (or fetched by `topic_images.py`). Clamp to reasonable bounds: title ≤ 90 chars, line ≤ 200, label ≤ 60, text ≤ 600 per image ≤ 4, tabs ≤ 6, cards ≤ 8.

5. **Keep the panel closed** for ordinary conversation, acknowledgements, and answers where visuals add no meaningful value. The model should fall back to text response.

### Secondary priority: **Problem B — Visual fidelity refinements**

After Problem A is resolved, address the remaining fidelity gaps:

1. **Evaluate corner brackets** on gallery figures — add if they improve ITACHI-like quality without violating CSP
2. **Evaluate bottom source line** — decide between ITACHI's single source line vs Friday's per-photo credits
3. **Confirm cursor design** remains chip-based (brand) with 0.7 s / 28 px arc (matches ITACHI motion)
4. **Verify no regression** in existing briefing behaviour when any changes are made
5. **Run full verification** (unit tests + Playwright if feasible) to confirm all 19 screenshot checks still pass

### Success metrics:

- **Automatic activation:** ≥ 80% of appropriate informational queries trigger the briefing panel (measured over a representative sample)
- **No false positives:** < 5% of ordinary conversation/acknowledgement queries trigger the briefing
- **Visual fidelity:** all settled states from Phase 2 verification still pass (tip error ≤ 0.04 px, cursor containment, tour, cleanup)
- **Performance:** no degradation — server +0.7 pp CPU max, browser +30 MB while open, released after close
- **Theme preserved:** cyan/teal throughout; no crimson/red; no floating eye/Sharingan

### Uncertainties requiring further investigation:

- How the model (Gemini/Groq) will respond to a strengthened system instruction — untested against a real provider in this task
- Whether a pre-detection step would produce more consistent results than relying on the model alone
- Exact boundary between "visuals add value" and "visuals add overhead" for diverse query types
- Whether the current `present_briefing` schema (1–3 tabs × 2–4 cards) is the right granularity or should be more flexible
- How to handle multi-turn conversations where the first turn triggers briefing but subsequent turns may not need it

---

## 12. Uncertainties

### Could not verify (access/method limitations):

| Uncertainty | Why unverified | Potential impact |
|---|---|---|
| **Real model-driven briefing** | No real `generateContent` call emitting `present_briefing` was made during Phase 2; verification used fake provider + demo endpoint only | The model's willingness to call `present_briefing` and its argument shape are untested against Gemini/Groq |
| **Pre-detection trigger design** | No implementation attempted yet; would require new code path outside current tool loop | If automatic activation is needed, the detection mechanism design is unresolved |
| **Broad test suite state** | 3 pre-existing provider-env failures + 1 missing-installer error exist in the full suite (475 tests); these are unrelated to briefing but mean suite is not 100 % green | Future changes could interact with these pre-existing issues; need clean baseline |
| **Playwright verification on this machine** | The verification scripts (`verify_briefing.py`, `verify_visual.py`) require a headless Edge session on port 5015; not run in this session | Visual fidelity claims rely on previously captured screenshots, not current run |
| **OTTO** (offline TTS vs streaming) | Voice Studio local TTS path exists but was not exercised; Deepgram/Gemini TTS verified | Not directly relevant to graphical presentation but part of full Friday behaviour |
| **Ollama local model connectivity** | Tests that build `FridayBrain` without provider resolve to Olloma; "ollama is not connected" error observed | If a local model is selected, the briefing pipeline must work without any cloud provider |
| **Screen share / camera vision interaction** | `FRIDAY_SCREEN_SHARE` and `FRIDAY_CAMERA_VISION` env vars not set/tested in this context | These features could potentially interact with briefing panel display if both are active |
| **Multi-monitor DPI scaling** | ITACHI uses `GetDpiForMonitor`; Friday positions are CSS px; behaviour at non-100% scaling not tested | If users run on high-DPI multi-monitor setups, cursor target positioning could drift |

### Known working state (verified):

- 13/13 `test_briefing.py` unit tests pass
- 12/12 `test_topic_images.py` unit tests pass
- 95/95 targeted regression tests pass (weather, api usage, app, setup, office routes)
- Phase 2 Playwright verification: 19/19 screenshots pass, all defects fixed and recaptured
- Tip error ≤ 0.04 px from Spot() on every settled state across all tested viewports (1024×768 through 1920×1080, DPR 2, reduced motion)
- Briefing cleanup: 3.2 s after close, 0 children in DOM, no cursor element, `BriefingSystem.visible === false`
- Server cost: within noise (+0.7 pp one core, 0 MB RSS growth); browser +~30 MB while open, released after close
- CSP compliance: all images from `/static/`, no remote URLs, no innerHTML for model text
- Theme: cyan/teel throughout; no crimson/red; no floating eye or Sharingan-style imagery

---

## Report Location

**Context handover report:** `CONTEXT_HANDOVER_REPORT.md` (this file)

**Next task:** The implementation phase will begin after this context handover. The most important next step is to address **Problem A** (automatic graphical presentation) by strengthening the system instruction and/or adding topic detection to make the briefing panel the default for appropriate informational queries.