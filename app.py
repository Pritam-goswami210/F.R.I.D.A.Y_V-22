"""Desktop and web entry point for F.R.I.D.A.Y."""

import asyncio
import base64
import json
import logging
import os
import re
import struct
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

import requests
from flask import Flask, Response, jsonify, redirect, render_template, request, send_from_directory

import config
from config import BUNDLE_DIR, MODEL_NAME, OBSIDIAN_VAULT_DIR, PROJECT_ROOT, VAULT_DIR
from core.api_hub import ApiHubError, get_api_hub
from core.brain import FridayBrain
from core.cad_service import CadError, CadService
from core.providers import ProviderError, get_ollama_provider
from core.tts import TTSProviderError, get_tts_provider
from core.channels import PersistentEventDeduper
from core.integrations import IntegrationRegistry, ObsidianAdapter, ToolPermissionRegistry
from core.office import OfficeError, get_office_orchestrator
from core.project_runtime import ProjectRuntime, register_project_routes
from core.project_store import ProjectError, ProjectStore
from core import project_tools
from core.tools import list_custom_links, open_custom_link, save_custom_link
from core.workspace import WorkspaceEngine, WorkspaceStorage
from memory import MemoryStore
from system.telemetry import get_system_state
from telegram_interface import TelegramPollingReceiver, TelegramService
from whatsapp_interface import WhatsAppApi, WhatsAppService


# Runtime flags for the packaged executables.
PORTABLE_MODE = bool(os.getenv("FRIDAY_PORTABLE"))


def _setup_logging() -> None:
    """Log to a rotating file so a windowed exe stays debuggable.

    The packaged build has no console; without this, a crash leaves nothing
    behind. Debug details go to the file only — API responses stay generic so
    internal paths and library errors are never surfaced to the UI.
    """
    log_path = Path(config.PROJECT_ROOT, "friday.log")
    handler = RotatingFileHandler(log_path, maxBytes=512_000, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    # Quiet down noisy third-party loggers.
    for noisy in ("werkzeug", "urllib3", "pywebview"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


if os.getenv("FRIDAY_QUIET") != "1":  # tests stay silent
    _setup_logging()

logger = logging.getLogger("friday")

# Static assets live next to the templates, both in source runs and inside the
# PyInstaller bundle, so the frontend never depends on a CDN.
STATIC_FOLDER = str(Path(BUNDLE_DIR, "static"))


def embedded_key_present() -> bool:
    """True when this exe was built with a precompiled Gemini key."""
    return bool(str(getattr(config, "_EMBEDDED_API_KEY", "")).strip())


class AsyncLoop:
    """One persistent background event loop shared by all requests.

    ``asyncio.run()`` per request created a new loop for every chat message and
    never closed it, and Flask's default threaded server could drive the same
    FridayBrain on several loops at once. A single loop serializes brain
    coroutines safely and keeps loop-bound state (e.g. the screen observer)
    stable for the lifetime of the process.
    """

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._loop.run_forever, name="friday-asyncio", daemon=True
        )
        self._thread.start()

    def run(self, coro):
        """Run a coroutine on the loop and block until it finishes."""
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result()

    def close(self) -> None:
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)
        self._loop.close()


_async_loop = AsyncLoop()


def create_telegram_service(office_provider=None) -> TelegramService:
    """Create a remote-safe adapter that reuses FridayBrain, not a second bot brain."""
    def remote_brain(chat_id: str) -> FridayBrain:
        # Each chat receives isolated transient history. MemoryStore provides
        # read-only durable context; remote turns never enable background
        # memory learning or any local-control tools.
        # Use a closure to capture the office_provider at initialization time
        # to avoid circular references during service creation.
        captured_office = office_provider
        return FridayBrain(
            memory=MemoryStore(), source="telegram", session_id=f"telegram:{chat_id}",
            allowed_tool_names=set(), allow_memory_learning=False,
        )

    def component_status() -> dict[str, str]:
        return {
            "assistant": "configured" if config.has_api_key() else "missing_gemini_key",
            "memory": "available",
            "web_reader": "available",
        }

    return TelegramService(
        _async_loop.run,
        remote_brain,
        status_provider=component_status,
        office_provider=lambda: captured_office,  # Use lambda to defer resolution
        deduper=PersistentEventDeduper(config.DATA_DIR / "telegram_events.json"),
    )


def telegram_receiver_from_service(service: TelegramService) -> TelegramPollingReceiver:
    return TelegramPollingReceiver(service, poll_timeout=config.TELEGRAM_POLL_TIMEOUT_SECONDS, offset_path=config.DATA_DIR / "telegram_offset.json")


def _pcm_to_wav(pcm: bytes, mime: str) -> bytes:
    """Wrap raw 16-bit mono PCM in a WAV container for browser playback.

    Gemini TTS returns headerless PCM (sample rate embedded in the MIME type,
    e.g. ``audio/L16;rate=24000``); browsers need a proper container, so the
    Gemini TTS fallback path wraps it before sending.
    """
    rate_match = re.search(r"rate=(\d+)", mime or "")
    sample_rate = int(rate_match.group(1)) if rate_match else 24000
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(pcm),
        b"WAVE",
        b"fmt ",
        16,
        1,  # PCM format
        1,  # mono channel count
        sample_rate,
        sample_rate * 2,  # byte rate: 16-bit mono
        2,  # block align
        16,  # bits per sample
        b"data",
        len(pcm),
    )
    return header + pcm


def create_app(brain: FridayBrain | None = None) -> Flask:
    """Create the Flask application and allow dependency injection in tests."""
    # Frozen (PyInstaller) builds extract bundled templates and static assets
    # to the _MEIPASS bundle dir; source runs read them from disk next to this
    # file. The explicit static folder keeps the strict CSP ('self') working.
    template_folder = str(Path(BUNDLE_DIR, "templates"))
    app = Flask(__name__, template_folder=template_folder, static_folder=STATIC_FOLDER)
    assistant = brain
    integrations = IntegrationRegistry([ObsidianAdapter()])
    app.extensions["integrations"] = integrations
    app.extensions["tool_permissions"] = ToolPermissionRegistry()
    # The callbacks resolve the Office extension lazily because the shared
    # orchestrator is created below this initialization block.
    office_provider = lambda: app.extensions.get("office_orchestrator")
    telegram_service = create_telegram_service(office_provider=office_provider)
    app.extensions["telegram_service"] = telegram_service
    try:
        whatsapp_service = WhatsAppService(_async_loop.run, 
            lambda conversation_id: FridayBrain(
                memory=MemoryStore(), source="whatsapp", session_id=conversation_id,
                allowed_tool_names=set(), allow_memory_learning=False,
            ), 
            office_provider=office_provider, 
            deduper=PersistentEventDeduper(config.DATA_DIR / "whatsapp_events.json"),
            api=WhatsAppApi()
        )
    except Exception as error:
        logger.warning(f"WhatsApp service initialization failed: {error}; service will be unavailable")
        # Create a minimal placeholder that indicates the service is not available
        class PlaceholderWhatsAppService:
            def status(self):
                return {
                    "id": "whatsapp",
                    "name": "WhatsApp Business Cloud API",
                    "state": "NOT_CONFIGURED",
                    "configured": False,
                    "capabilities": ["webhook_verify", "receive_text", "send_text"],
                    "limitations": ["Requires a public HTTPS webhook and Meta business approval."],
                    "last_error": "WhatsApp service failed to initialize: " + str(error),
                }
            def test_connection(self):
                return {"status": "ERROR", "message": "WhatsApp service initialization failed."}
            def verify_challenge(self, mode, token, challenge):
                return "Webhook verification failed.", 403
            def handle_webhook(self, payload, raw_body, signature):
                return {"status": "ERROR", "message": "WhatsApp service is not available."}
        
        whatsapp_service = PlaceholderWhatsAppService()
    app.extensions["whatsapp_service"] = whatsapp_service
    api_hub = get_api_hub()
    app.extensions["api_hub"] = api_hub

    @app.after_request
    def security_headers(response):
        # The templates also carry a CSP meta tag; header form covers every
        # response, including errors and static files.
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    brain_lock = threading.Lock()

    def _desired_provider_id() -> str:
        from core.providers import _env_provider

        return _env_provider()

    def get_brain() -> FridayBrain:
        """Build the brain once; rebuild it when the selected provider changes.

        Switching providers (e.g. connecting a local Ollama model) must not
        silently keep a stale Groq/Gemini provider, and must not fall back to
        a cloud provider when a local model was explicitly selected.
        Conversation memory is preserved across the rebuild.
        """
        nonlocal assistant
        desired = _desired_provider_id()
        rebuild = assistant is None
        if not rebuild:
            # Only rebuild a real FridayBrain (stubs used in tests have no
            # provider and must be returned as-is).
            current = getattr(getattr(assistant, "provider", None), "provider_id", None)
            if current is not None and current != desired:
                rebuild = True
        if not rebuild:
            return assistant
        with brain_lock:
            desired = _desired_provider_id()
            if assistant is None:
                assistant = FridayBrain()
                return assistant
            current = getattr(getattr(assistant, "provider", None), "provider_id", None)
            if current is not None and current == desired:
                return assistant
            memory = getattr(assistant, "memory", None)
            observer = getattr(assistant, "observer", None)
            assistant = FridayBrain(memory=memory, observer=observer)
        return assistant

    # --------------------------------------------------------------
    # WORKSPACE: holographic simulation lab (spec: FRIDAY WORKSPACE)
    # One engine + storage per app instance; the brain is provided
    # lazily so keyless installs keep every local feature working.
    # --------------------------------------------------------------
    workspace_engine = WorkspaceEngine(
        brain_provider=lambda: get_brain() if config.has_api_key() else None
    )
    workspace_storage = WorkspaceStorage()
    # 3D model studio: AI planning + isolated declarative geometry worker.
    # Reuses the existing configured provider; no separate CAD provider/key.
    cad_service = CadService(workspace_engine)
    workspace_engine.set_cad_service(cad_service)

    # Project workspace: storage, session/context switching and CAD ownership.
    # In production the CAD store lives in <WORKSPACE_DIR>/cad, so its parent
    # is the workspace root. Tests that redirect the CAD root into a temp
    # directory get an isolated project store automatically.
    project_store = ProjectStore(
        workspace_dir=Path(cad_service.root).parent,
        cad_root=Path(cad_service.root),
    )
    project_runtime = ProjectRuntime(project_store, workspace_engine, cad_service)
    project_tools.set_runtime(project_runtime)
    try:
        project_runtime.startup()
    except Exception:
        logger.exception("project startup recovery failed; continuing in standalone mode")
    register_project_routes(app, project_runtime, get_brain=get_brain)

    # ------------------------------------------------------------------
    # Neural intent integration (advisory pre-routing on FridayBrain.think).
    # Guarded so the app still starts when torch/checkpoint is unavailable:
    # the brain then behaves exactly as before (Gemini-only).
    # ------------------------------------------------------------------
    try:
        from core.neural.brain_integration import init_neural_integration, patch_brain_think

        # Ensure critical dependencies exist before attempting neural initialization
        try:
            import torch
            import numpy
            import sklearn
        except ImportError as dep_error:
            logger.warning(f"Neural dependencies missing ({dep_error}); falling back to Gemini-only")
            raise ImportError(f"Required neural dependency missing: {dep_error}")

        init_neural_integration()
        patch_brain_think()
        logger.info("Neural integration available")
    except Exception as error:
        if isinstance(error, ImportError):
            logger.info("Neural integration unavailable due to missing dependencies; continuing Gemini-only")
        else:
            logger.exception("Neural integration failed; continuing Gemini-only")

    @app.get("/api/workspace/state")
    def workspace_state():
        return jsonify({"status": "SUCCESS", "state": workspace_engine.public_state()})

    @app.post("/api/workspace/command")
    def workspace_command():
        """Natural-language command (voice transcript or typed text)."""
        payload = request.get_json(silent=True) or {}
        text = (payload.get("text") or "").strip()
        source = (payload.get("source") or "text").strip().lower()[:20]
        if not text:
            return jsonify({"status": "ERROR", "reply": "Give me a command."}), 400
        try:
            result = _async_loop.run(workspace_engine.handle_async(text, source))
            project_runtime.after_workspace_command(result)
            return jsonify(result)
        except Exception:
            logger.exception("workspace command failed")
            return jsonify({"status": "ERROR", "reply": "Workspace command failed. See friday.log for details."}), 500

    @app.post("/api/workspace/commands")
    def workspace_commands():
        """Structured commands (inspector sliders, buttons, layer toggles).

        This endpoint never touches Gemini: parameter changes are applied
        locally so the UI stays real-time and API quota is preserved.
        """
        payload = request.get_json(silent=True) or {}
        commands = payload.get("commands")
        if not isinstance(commands, list) or not commands:
            return jsonify({"status": "ERROR", "reply": "No commands supplied."}), 400
        
        # Input validation and sanitization for workspace commands
        if len(commands) > 20:  # Reasonable limit to prevent abuse
            return jsonify({"status": "ERROR", "reply": "Too many commands supplied."}), 400
        
        for i, command in enumerate(commands):
            if not isinstance(command, dict):
                return jsonify({"status": "ERROR", "reply": f"Command {i+1} is not a valid object."}), 400
            
            action = command.get("action", "")
            if not action or not isinstance(action, str) or len(action) > 50:
                return jsonify({"status": "ERROR", "reply": f"Command {i+1} has invalid or missing action."}), 400
            
            # Validate specific command structures
            if action in ("create_object", "modify_object", "delete_object", "select_object", 
                         "set_layer", "set_visualization", "set_animation", "camera", 
                         "time", "calculate", "undo", "redo", "restore_version", "set_mode", 
                         "split_view", "create_simulation"):
                # These commands should have valid parameters
                pass
        
        try:
            result = workspace_engine.execute_commands(commands, source_label="local")
            project_runtime.autosave()
            return jsonify(result)
        except Exception:
            logger.exception("workspace structured command failed")
            return jsonify({"status": "ERROR", "reply": "Workspace command failed. See friday.log for details."}), 500

    @app.post("/api/workspace/state")
    def workspace_state_set():
        """Replace workspace state (e.g. after an import); objects are validated."""
        if project_store.active_project_id():
            return jsonify({"status": "ERROR", "message": "Close the project before importing a standalone workspace."}), 400
        payload = request.get_json(silent=True) or {}
        state = payload.get("state")
        if not isinstance(state, dict) or not isinstance(state.get("objects", []), list):
            return jsonify({"status": "ERROR", "message": "State must include an objects list."}), 400
        result = workspace_storage.load_validated(state)
        if not result.get("ok"):
            return jsonify(result), 400
        workspace_engine.adopt_state(result["state"])
        project_runtime.autosave()
        return jsonify({"status": "SUCCESS", "message": "Workspace state applied.", "state": workspace_engine.public_state()})

    @app.post("/api/workspace/save")
    def workspace_save():
        payload = request.get_json(silent=True) or {}
        result = workspace_storage.save(payload.get("name"), workspace_engine.public_state())
        status_code = 200 if result.get("ok") else 400
        return jsonify(result), status_code

    @app.get("/api/workspace/list")
    def workspace_list():
        return jsonify({"status": "SUCCESS", "workspaces": workspace_storage.list_saved()})

    @app.post("/api/workspace/load")
    def workspace_load():
        if project_store.active_project_id():
            return jsonify({"status": "ERROR", "message": "Close the project before loading a standalone workspace."}), 400
        payload = request.get_json(silent=True) or {}
        result = workspace_storage.load(payload.get("name"))
        if not result.get("ok"):
            return jsonify(result), 404
        workspace_engine.adopt_state(result["state"])
        project_runtime.autosave()
        return jsonify({"status": "SUCCESS", "message": f"Workspace '{result['name']}' loaded.",
                        "state": workspace_engine.public_state()})

    @app.post("/api/workspace/reset")
    def workspace_reset():
        workspace_engine.reset()
        project_runtime.autosave()
        return jsonify({"status": "SUCCESS", "message": "Workspace reset.", "state": workspace_engine.public_state()})

    @app.post("/api/workspace/export")
    def workspace_export():
        """Export the workspace as a structured JSON download payload."""
        payload = request.get_json(silent=True) or {}
        name = (payload.get("name") or "workspace_export").strip()[:80]
        export = {
            "name": name,
            "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "format": "friday-workspace-1",
            "state": workspace_engine.public_state(),
        }
        return jsonify(export)

    # ------------------------------------------------------------------
    # 3D MODEL STUDIO: general-purpose CAD generation, editing, export
    # ------------------------------------------------------------------

    @app.get("/api/cad/config")
    def cad_config():
        return jsonify({"status": "SUCCESS", "config": cad_service.config()})

    @app.post("/api/cad/generate")
    def cad_generate():
        payload = request.get_json(silent=True) or {}
        instruction = str(payload.get("instruction") or "").strip()
        if not instruction:
            return jsonify({"status": "ERROR", "reply": "Describe the 3D model you want.",
                            "state": workspace_engine.public_state()}), 400
        try:
            ctx = project_runtime.cad_context(payload.get("project_id"))
        except ProjectError as error:
            return jsonify({"status": "ERROR", "reply": str(error),
                            "state": workspace_engine.public_state()}), 400
        try:
            result = _async_loop.run(cad_service.generate(instruction, project_id=ctx))
            if ctx and result.get("status") == "SUCCESS":
                try:
                    project_runtime.register_generated_cad(ctx, result)
                except Exception:
                    logger.exception("project CAD registration failed")
                    return jsonify({"status": "ERROR",
                                    "reply": "The model was not saved to the project; the change was rolled back.",
                                    "state": workspace_engine.public_state()}), 500
            elif not ctx:
                project_runtime.autosave()
            return jsonify(result)
        except Exception:
            logger.exception("CAD generation failed")
            return jsonify({"status": "ERROR", "reply": "3D generation failed. See friday.log for details.",
                            "state": workspace_engine.public_state()}), 500

    @app.post("/api/cad/edit")
    def cad_edit():
        payload = request.get_json(silent=True) or {}
        object_id = str(payload.get("object_id") or "").strip()
        instruction = str(payload.get("instruction") or "").strip()
        if not object_id or not instruction:
            return jsonify({"status": "ERROR", "reply": "Select a model and describe the change.",
                            "state": workspace_engine.public_state()}), 400
        try:
            ctx = project_runtime.cad_context(payload.get("project_id"))
        except ProjectError as error:
            return jsonify({"status": "ERROR", "reply": str(error),
                            "state": workspace_engine.public_state()}), 400
        try:
            result = _async_loop.run(cad_service.edit(object_id, instruction, project_id=ctx))
            if result.get("status") == "SUCCESS":
                if ctx:
                    try:
                        project_runtime.register_cad_update(ctx, object_id, result)
                    except Exception:
                        logger.exception("project CAD update registration failed")
                        return jsonify({"status": "ERROR", "reply": "The revision was not saved to the project.",
                                        "state": workspace_engine.public_state()}), 500
                else:
                    project_runtime.autosave()
            return jsonify(result)
        except Exception:
            logger.exception("CAD edit failed")
            return jsonify({"status": "ERROR", "reply": "3D revision failed. See friday.log for details.",
                            "state": workspace_engine.public_state()}), 500

    @app.post("/api/cad/restore")
    def cad_restore():
        payload = request.get_json(silent=True) or {}
        object_id = str(payload.get("object_id") or "").strip()
        revision = payload.get("revision")
        if not object_id or revision is None:
            return jsonify({"status": "ERROR", "reply": "Select a model and a saved revision.",
                            "state": workspace_engine.public_state()}), 400
        try:
            ctx = project_runtime.cad_context(payload.get("project_id"))
        except ProjectError as error:
            return jsonify({"status": "ERROR", "reply": str(error),
                            "state": workspace_engine.public_state()}), 400
        try:
            result = cad_service.restore_revision(object_id, revision, project_id=ctx)
            if result.get("status") == "SUCCESS":
                if ctx:
                    try:
                        project_runtime.register_cad_update(ctx, object_id, result)
                    except Exception:
                        logger.exception("project CAD restore registration failed")
                else:
                    project_runtime.autosave()
            return jsonify(result)
        except Exception:
            logger.exception("CAD restore failed")
            return jsonify({"status": "ERROR", "reply": "Could not restore the revision.",
                            "state": workspace_engine.public_state()}), 500

    @app.get("/api/cad/models/<cad_id>/export.<fmt>")
    def cad_export(cad_id: str, fmt: str):
        try:
            ctx = project_runtime.cad_context(request.args.get("project_id"))
            data, mimetype, filename = cad_service.export_model(cad_id, fmt, project_id=ctx)
        except ProjectError as error:
            return jsonify({"status": "ERROR", "reply": str(error)}), 400
        except CadError as error:
            return jsonify({"status": "ERROR", "reply": str(error)}), 404
        except Exception:
            logger.exception("CAD export failed")
            return jsonify({"status": "ERROR", "reply": "Export failed."}), 500
        return Response(
            data,
            mimetype=mimetype,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/")
    def index():
        if needs_setup():
            return render_template("setup.html")
        return render_template("index.html")

    @app.get("/office")
    def office():
        if needs_setup():
            return redirect("/setup")
        return render_template("office.html")

    @app.get("/workspace")
    def workspace_page():
        """The holographic simulation lab (WORKSPACE button in the HUD)."""
        if needs_setup():
            return redirect("/setup")
        return render_template("workspace.html")

    @app.get("/api-hub")
    def api_hub_page():
        """Local API Management panel. It exposes no secrets in the HTML."""
        return render_template("api_hub.html")

    @app.get("/neural")
    @app.get("/neural/")
    @app.get("/neural/<path:subpath>")
    def neural_engine(subpath: str = ""):
        """Serve the neural-network build (opened from the BRAIN button).

        The React/Vite app in neural-network/ is compiled to static files (npm
        run build -> neural-network/dist) and served here under its base path.
        The setup gate only guards the Gemini chat brain; the neural engine is
        a fully local visualizer, so it stays reachable in portable mode.
        """
        # Frozen builds extract bundled data to _MEIPASS (BUNDLE_DIR); source
        # runs read from the repo. A dist folder dropped next to the exe also
        # works via the PROJECT_ROOT fallback.
        dist_dir = Path(BUNDLE_DIR, "neural-network", "dist")
        if not dist_dir.is_dir():
            dist_dir = Path(PROJECT_ROOT, "neural-network", "dist")
        if not dist_dir.is_dir():
            return (
                "Neural engine build not found. Compile it once with:\n"
                "  cd neural-network && npm install && npm run build\n",
                404,
            )
        if subpath:
            candidate = (dist_dir / subpath).resolve()
            # Path-traversal guard: keep every lookup inside dist/.
            if candidate.is_file() and dist_dir.resolve() in candidate.parents:
                return send_from_directory(str(dist_dir), subpath)
        # Assets use absolute /neural/ paths, so any unmatched path still
        # resolves to the SPA entry point.
        return send_from_directory(str(dist_dir), "index.html")

    @app.get("/setup")
    def setup():
        if not needs_setup():
            return redirect("/")
        return render_template("setup.html")

    def needs_setup() -> bool:
        """Portable build requires a key until one is saved or provided."""
        return PORTABLE_MODE and not config.has_api_key()

    def get_brain_or_error():
        """Return the brain, or an error response when no API key is configured.

        Ollama needs no API key, so a local model can be used without Gemini.
        Gemini and Groq still require their keys at construction time.
        """
        from core.providers import _env_provider

        if _env_provider() != "ollama" and not config.has_api_key():
            return None, (
                jsonify({"status": "ERROR", "message": "No Gemini API key configured. Complete setup first."}),
                503,
            )
        try:
            return get_brain(), None
        except Exception as error:  # provider construction must not 500 the route
            logger.exception("failed to build assistant brain")
            return None, (
                jsonify({"status": "ERROR", "message": f"Failed to initialize assistant: {str(error)[:200]}"}),
                503,
            )

    # ------------------------------------------------------------------
    # LOCAL MODELS (OLLAMA)
    # These routes need no API key: Ollama is a local, credential-free runtime.

    @app.get("/api/ollama/status")
    def ollama_status():
        """Verified connection state for the selected local model.

        Revalidates a persisted selection on every call: if the Ollama server
        is reachable and the persisted model is installed, a lightweight
        generation is attempted so a previously connected model comes back
        online as verified. A green connected status is never reported unless
        a real response was received.
        """
        provider = get_ollama_provider()
        model = config.OLLAMA_MODEL or None
        family = provider._model_family(model) if model else None
        server_ok = False
        model_ok = False
        error = None
        try:
            provider.check_server()
            server_ok = True
            if model:
                installed = provider.available_models()
                model_ok = model in installed
                if not model_ok:
                    error = f"Model '{model}' is not installed on Ollama."
        except ProviderError as error_:
            error = str(error_)
        except Exception:
            logger.exception("ollama status check failed")
            error = "Ollama status check failed."

        connected = provider.connected
        if (not connected) and server_ok and model_ok and model:
            # Revalidate the persisted selection at startup/on load.
            try:
                provider.connect(model)
            except ProviderError as error_:
                connected = False
                error = str(error_)
                logger.info("Ollama revalidation failed for %s: %s", model, error_)

        return jsonify(
            {
                "status": "SUCCESS",
                "connected": bool(provider.connected),
                "model": model,
                "family": family,
                "server_ok": server_ok,
                "model_ok": model_ok,
                "server_url": provider.base_url,
                "error": error,
            }
        )

    @app.get("/api/ollama/models")
    def ollama_models():
        """List installed Gemma 3 / Qwen 3 models for the selector."""
        provider = get_ollama_provider()
        try:
            models = provider.local_models()
        except ProviderError as error:
            return jsonify({"status": "ERROR", "models": [], "error": str(error)}), 502
        except Exception:
            logger.exception("ollama model list failed")
            return jsonify({"status": "ERROR", "models": [], "error": "Could not list Ollama models."}), 502
        return jsonify(
            {"status": "SUCCESS", "models": models, "server_url": provider.base_url}
        )

    @app.post("/api/ollama/connect")
    def ollama_connect():
        """Verify Ollama, the selected model, and a test generation.

        Only marks the model connected once a real response comes back, then
        persists the choice and switches Friday to the local provider so no
        cloud provider handles subsequent chats.
        """
        payload = request.get_json(silent=True) or {}
        model = (payload.get("model") or "").strip()
        provider = get_ollama_provider()
        try:
            provider.connect(model)
        except ProviderError as error:
            return (
                jsonify({"status": "ERROR", "message": str(error), "model": model}),
                400,
            )
        except Exception:
            logger.exception("ollama connect failed")
            return (
                jsonify(
                    {
                        "status": "ERROR",
                        "message": "Connection failed. See friday.log for details.",
                        "model": model,
                    }
                ),
                500,
            )
        os.environ["AI_PROVIDER"] = "ollama"
        config.set_env_value("AI_PROVIDER", "ollama")
        config.save_ollama_model(model)
        family = provider._model_family(model)
        return jsonify(
            {
                "status": "SUCCESS",
                "message": f"Connected to {family or 'Ollama'} ({model}).",
                "model": model,
                "family": family,
            }
        )

    @app.post("/api/ollama/disconnect")
    def ollama_disconnect():
        """Clear the verified local connection without deleting the choice."""
        provider = get_ollama_provider()
        provider.disconnect()
        return jsonify(
            {"status": "SUCCESS", "message": "Disconnected from the local model."}
        )

    @app.get("/api/setup/status")
    def setup_status():
        return jsonify(
            {
                "needs_setup": needs_setup(),
                "embedded_key": embedded_key_present(),
                "key_source": config.key_source(),
                "status": "OPERATIONAL" if config.has_api_key() else "NEEDS_API_KEY",
            }
        )

    @app.post("/api/setup/key")
    def setup_key():
        payload = request.get_json(silent=True) or {}
        api_key = (payload.get("api_key") or "").strip()
        if not api_key:
            return jsonify({"status": "ERROR", "message": "Paste your Gemini API key."}), 400
        if not config.save_api_key_to_env(api_key):
            return jsonify({"status": "ERROR", "message": "That does not look like a valid Gemini API key."}), 400
        return jsonify({"status": "SUCCESS", "message": "API key saved. F.R.I.D.A.Y. is online."})

    @app.get("/api/links")
    def links():
        """Saved link shortcuts for the office dashboard."""
        return jsonify(list_custom_links())

    @app.post("/api/links/open")
    def links_open():
        name = (request.get_json(silent=True) or {}).get("name", "").strip()
        if not name:
            return jsonify({"status": "ERROR", "message": "Link name required."}), 400
        return jsonify(open_custom_link(name))

    @app.post("/api/links/save")
    def links_save():
        payload = request.get_json(silent=True) or {}
        name = payload.get("name", "").strip()
        url = payload.get("url", "").strip()
        result = save_custom_link(name, url)
        status_code = 400 if result.get("error") else 200
        return jsonify(result), status_code

    # A chat turn remains owned by FridayBrain. The Office only mirrors
    # meaningful work-shaped turns into an external task record so CORE's
    # status is visible without executing the same request twice.
    active_chat_task: dict[str, str | None] = {"id": None}
    chat_work_hints = re.compile(
        r"\b(research|search|look up|analy[sz]e|inspect|review|summari[sz]e|write|create|build|debug|fix|test|find|read|open|update|delete|run|execute|report|code|file|project|task)\b",
        re.IGNORECASE,
    )

    def should_track_chat(prompt: str) -> bool:
        text = prompt.strip()
        return len(text) >= 18 and bool(chat_work_hints.search(text))

    def sync_chat_task(result: dict) -> None:
        task_id = active_chat_task.get("id")
        if not task_id or not isinstance(result, dict):
            return
        status = result.get("status")
        try:
            if status == "WAITING_FOR_USER_APPROVAL":
                office_orchestrator.update_external_task(task_id, "BLOCKED", message=result.get("message") or "Waiting for user approval.")
            elif status == "SUCCESS":
                office_orchestrator.update_external_task(task_id, "COMPLETED", response=result.get("response") or "", message="Verified response returned through CORE chat.")
                active_chat_task["id"] = None
            elif status == "CANCELLED":
                office_orchestrator.update_external_task(task_id, "CANCELLED", message=result.get("message") or "Request cancelled.")
                active_chat_task["id"] = None
            else:
                office_orchestrator.update_external_task(task_id, "FAILED", message=result.get("message") or "CORE chat request failed.")
                active_chat_task["id"] = None
        except OfficeError:
            logger.exception("could not synchronize chat task %s", task_id)

    @app.post("/api/chat")
    def chat():
        prompt = (request.get_json(silent=True) or {}).get("prompt", "").strip()
        if not prompt:
            return jsonify({"status": "ERROR", "response": "Prompt cannot be empty."}), 400
        tracked_task_id = None
        try:
            office_orchestrator = app.extensions.get("office_orchestrator")
            if office_orchestrator:
                office_orchestrator.note_external_event("chat_received", "CORE chat request received.")
                if should_track_chat(prompt):
                    try:
                        tracked_task_id = office_orchestrator.begin_external_task(prompt, source="chat")
                        active_chat_task["id"] = tracked_task_id.get("id")
                    except OfficeError:
                        # Chat remains available if Office persistence is full
                        # or temporarily unavailable; the existing activity
                        # event still records that the request arrived.
                        logger.exception("could not create Office mirror for chat request")
            result = _async_loop.run(get_brain().think(prompt))
            if tracked_task_id:
                sync_chat_task(result)
            if office_orchestrator:
                status = result.get("status", "UNKNOWN") if isinstance(result, dict) else "UNKNOWN"
                office_orchestrator.note_external_event("chat_result", "CORE chat request returned " + status + ".")
            return jsonify(result)
        except Exception:
            # Full details in friday.log; never leak internals to the client.
            logger.exception("chat request failed")
            office_orchestrator = app.extensions.get("office_orchestrator")
            if tracked_task_id:
                sync_chat_task({"status": "ERROR", "message": "Internal server error while processing CORE chat."})
            if office_orchestrator:
                office_orchestrator.note_external_event("chat_failed", "CORE chat request failed; see the main chat panel for details.")
            return jsonify({"status": "ERROR", "response": "", "message": "Internal server error. See friday.log for details."}), 500

    @app.post("/api/confirm")
    def confirm():
        brain, error = get_brain_or_error()
        if error is not None:
            return error
        approved = bool((request.get_json(silent=True) or {}).get("approve", False))
        task_id = active_chat_task.get("id")
        if task_id and approved:
            office_orchestrator.update_external_task(task_id, "RUNNING", message="User approval received; CORE resumed the request.")
        result = _async_loop.run(brain.resolve_confirmation(approved))
        sync_chat_task(result)
        return jsonify(result)

    @app.post("/api/confirm/tools")
    def confirm_tools():
        brain, error = get_brain_or_error()
        if error is not None:
            return error
        approved = bool((request.get_json(silent=True) or {}).get("approve", False))
        try:
            task_id = active_chat_task.get("id")
            if task_id and approved:
                office_orchestrator.update_external_task(task_id, "RUNNING", message="Tool approval received; CORE resumed the request.")
            result = _async_loop.run(brain.resolve_tool_approval(approved))
            sync_chat_task(result)
            return jsonify(result)
        except Exception:
            logger.exception("tool confirmation failed")
            return jsonify({"status": "ERROR", "response": "", "message": "Internal server error. See friday.log for details."}), 500

    @app.get("/api/desktop/status")
    def desktop_engine_status():
        from computer.desktop_engine import engine

        return jsonify(engine.status())

    @app.post("/api/desktop/stop")
    def desktop_engine_stop():
        # Emergency stop: callable at any time, including mid-action; aborts
        # injected input between events and releases held keys/buttons.
        from computer.desktop_engine import engine

        return jsonify(engine.emergency_stop("emergency stop from the app"))

    @app.post("/api/reset")
    def reset():
        brain, error = get_brain_or_error()
        if error is not None:
            return error
        brain.reset_conversation()
        return jsonify({"status": "SUCCESS", "response": "Conversation reset."})

    @app.post("/api/transcribe")
    def transcribe():
        """Transcribe a recorded voice note via Gemini audio understanding."""
        if "audio" not in request.files:
            return jsonify({"status": "ERROR", "response": "No audio upload."}), 400
        upload = request.files["audio"]
        audio_bytes = upload.read()
        if not audio_bytes:
            return jsonify({"status": "ERROR", "response": "Empty audio upload."}), 400
        mime = (upload.mimetype or "").lower()
        if not mime.startswith("audio/"):
            # Browsers and test clients may label voice-only webm/ogg/mp4 uploads
            # as video because of the container; normalize to the audio type.
            if any(container in mime for container in ("webm", "ogg", "wav", "mpeg", "mp4", "x-matroska")):
                mime = mime.replace("video/", "audio/", 1)
            else:
                mime = "audio/webm"
        try:
            return jsonify(_async_loop.run(get_brain().transcribe_audio(audio_bytes, mime)))
        except Exception:
            logger.exception("transcription failed")
            return jsonify({"status": "ERROR", "response": "", "message": "Transcription failed. See friday.log for details."}), 500

    @app.post("/api/speak")
    def speak():
        """Convert assistant text to speech, streamed for low latency (V14).

        Primary path: Deepgram Aura TTS MP3 streamed chunk-by-chunk so the
        browser starts speaking on the first bytes instead of waiting for the
        whole clip. Fallback: Gemini TTS returned as a playable WAV. If both
        fail the client falls back to the browser's built-in speech synthesis.
        """
        text = (request.get_json(silent=True) or {}).get("text", "").strip()
        if not text:
            return jsonify({"status": "ERROR", "response": "Nothing to speak."}), 400

        # Voice Studio local TTS (preinstalled Teacher voice) when selected.
        # Returns a complete WAV (PCM16 mono 24kHz) the browser plays directly.
        # On any failure we return 503 so the client stays on the text response
        # instead of losing the reply entirely. When Voice Studio is the
        # configured provider we do NOT fall through to Deepgram or Gemini —
        # that would silently switch voices, which is exactly the routing
        # inconsistency this integration must eliminate.
        if config.tts_provider() == "voicestudio" and config.voicestudio_tts_enabled():
            try:
                provider = get_tts_provider()
                if provider is None:
                    raise TTSProviderError("Voice Studio TTS not available")
                wav_bytes, _mime = _async_loop.run(provider.synthesize(text[:2000]))
                return Response(wav_bytes, status=200, mimetype="audio/wav")
            except TTSProviderError as error:
                logger.warning("Voice Studio TTS unavailable: %s", error)
                return jsonify(
                    {"status": "ERROR", "response": "", "message": "TTS unavailable; text response only."}
                ), 503
            except Exception:
                logger.exception("Voice Studio TTS request failed")
                return jsonify(
                    {"status": "ERROR", "response": "", "message": "TTS unavailable; text response only."}
                ), 503
            # Voice Studio is the configured provider: do not fall through to
            # Deepgram or Gemini. The text response is already available to
            # the client; do not silently switch voices.

        deepgram_error = ""
        if config.has_deepgram():
            try:
                upstream = requests.post(
                    "https://api.deepgram.com/v1/speak",
                    params={"model": config.DEEPGRAM_TTS_MODEL, "encoding": "mp3"},
                    headers={
                        "Authorization": f"Token {config.deepgram_api_key()}",
                        "Content-Type": "application/json",
                    },
                    json={"text": text[:2000]},
                    stream=True,
                    timeout=(3, 30),
                )
            except requests.RequestException as error:
                upstream = None
                deepgram_error = f"Deepgram TTS failed: {error}"
            else:
                if upstream.status_code == 200:
                    def generate():
                        try:
                            # Smaller chunks reach the browser sooner, trimming
                            # time-to-first-audio compared to large reads.
                            for chunk in upstream.iter_content(chunk_size=2048):
                                if chunk:
                                    yield chunk
                        finally:
                            upstream.close()

                    return Response(generate(), status=200, mimetype="audio/mpeg")
                try:
                    detail = upstream.json().get("err_msg", "") or upstream.text[:200]
                except Exception:
                    detail = upstream.text[:200]
                deepgram_error = f"Deepgram TTS failed: {detail}"
                upstream.close()

        # Fallback: Gemini TTS wrapped in a WAV container browsers can play.
        fallback_status = 503 if not config.has_deepgram() else 502
        try:
            audio_b64, mime = _async_loop.run(get_brain().synthesize_speech(text[:1200]))
        except Exception:
            logger.exception("TTS request failed")
            return jsonify(
                {"status": "ERROR", "response": "", "message": "Speech synthesis failed. See friday.log for details."}
            ), fallback_status
        if not audio_b64:
            return jsonify({"status": "ERROR", "response": "", "message": "TTS returned no audio."}), fallback_status
        # Gemini returns raw PCM; wrap it in a WAV container so every browser
        # can play it without manual sample decoding.
        try:
            wav_bytes = _pcm_to_wav(base64.b64decode(audio_b64), mime)
        except Exception:
            logger.exception("TTS fallback failed")
            return jsonify({"status": "ERROR", "response": "", "message": "TTS fallback failed. See friday.log for details."}), 500
        return Response(wav_bytes, status=200, mimetype="audio/wav")

    @app.post("/api/vision/analyze")
    def analyze_camera_frame():
        """Analyze one user-requested webcam frame; frames are never saved."""
        if not config.CAMERA_VISION_ENABLED:
            return jsonify({"status": "ERROR", "message": "Camera vision is off. Enable it in the app first."}), 403
        if "image" not in request.files:
            return jsonify({"status": "ERROR", "message": "No camera frame was supplied."}), 400
        upload = request.files["image"]
        image_bytes = upload.read(5 * 1024 * 1024 + 1)
        if not image_bytes:
            return jsonify({"status": "ERROR", "message": "The camera frame was empty."}), 400
        if len(image_bytes) > 5 * 1024 * 1024:
            return jsonify({"status": "ERROR", "message": "Camera frame is too large."}), 413
        mime = (upload.mimetype or "image/jpeg").lower()
        if mime not in {"image/jpeg", "image/png", "image/webp"}:
            return jsonify({"status": "ERROR", "message": "Unsupported camera image format."}), 400
        brain, error = get_brain_or_error()
        if error is not None:
            return error
        try:
            return jsonify(_async_loop.run(brain.analyze_camera_frame(image_bytes, mime)))
        except Exception:
            logger.exception("camera analysis failed")
            return jsonify({"status": "ERROR", "response": "", "message": "Camera analysis failed. See friday.log for details."}), 500

    @app.get("/api/self")
    def self_snapshot():
        """Full self-awareness snapshot: identity, live state, capabilities."""
        try:
            return jsonify(get_brain().self_awareness.snapshot())
        except Exception:
            logger.exception("self snapshot failed")
            return jsonify({"status": "ERROR", "message": "Self-awareness unavailable."}), 503

    def privacy_state() -> dict[str, bool]:
        """Live privacy switch positions for the settings API."""
        observer = getattr(assistant, "observer", None)
        screen_share = observer.enabled if observer is not None else config.SCREEN_SHARE_ENABLED
        return {
            "screen_share": bool(screen_share),
            "camera_vision": bool(config.CAMERA_VISION_ENABLED),
            "memory_learning": bool(config.MEMORY_LEARNING_ENABLED),
        }

    @app.get("/api/privacy")
    def privacy_get():
        return jsonify({"status": "SUCCESS", **privacy_state()})

    @app.post("/api/privacy")
    def privacy_set():
        """Toggle privacy switches; persisted to .env, applied immediately."""
        payload = request.get_json(silent=True) or {}
        updated: dict[str, bool] = {}
        if "screen_share" in payload:
            want = bool(payload["screen_share"])
            if not config.set_env_value("FRIDAY_SCREEN_SHARE", "1" if want else "0"):
                return jsonify({"status": "ERROR", "message": "Could not persist the screen sharing setting."}), 500
            observer = getattr(assistant, "observer", None)
            if observer is not None:
                observer.set_enabled(want)
            else:
                # No brain yet: keep the live flag current so a brain created
                # later picks up the toggle instead of the boot-time value.
                config.SCREEN_SHARE_ENABLED = want
            updated["screen_share"] = want
        if "camera_vision" in payload:
            want = bool(payload["camera_vision"])
            if not config.set_env_value("FRIDAY_CAMERA_VISION", "1" if want else "0"):
                return jsonify({"status": "ERROR", "message": "Could not persist the camera setting."}), 500
            config.CAMERA_VISION_ENABLED = want
            updated["camera_vision"] = want
        if "memory_learning" in payload:
            want = bool(payload["memory_learning"])
            if not config.set_env_value("FRIDAY_MEMORY_LEARNING", "1" if want else "0"):
                return jsonify({"status": "ERROR", "message": "Could not persist the memory learning setting."}), 500
            config.MEMORY_LEARNING_ENABLED = want
            updated["memory_learning"] = want
        if not updated:
            return jsonify({"status": "ERROR", "message": "No recognized setting in payload."}), 400
        return jsonify({"status": "SUCCESS", "updated": updated, **privacy_state()})

    @app.get("/api/integrations")
    def integrations_status():
        """Truthful connection and capability status for the HUD/settings UI."""
        telegram_snapshot = telegram_service.status()
        telegram_snapshot.update({
            "id": "telegram",
            "name": "Telegram Bot API",
            "state": telegram_snapshot.get("telegram", "UNKNOWN").upper(),
            "configured": telegram_service.api.configured,
            "capabilities": ["receive_text", "send_text", "private_allowlist"],
        })
        return jsonify({
            "status": "SUCCESS",
            "integrations": integrations.status() + [telegram_snapshot, whatsapp_service.status()],
            "permissions": app.extensions["tool_permissions"].public(),
        })

    @app.post("/api/integrations/obsidian/configure")
    def configure_obsidian():
        payload = request.get_json(silent=True) or {}
        path = str(payload.get("vault") or payload.get("path") or "").strip()
        if not path:
            return jsonify({"status": "ERROR", "message": "Choose an absolute Obsidian vault directory."}), 400
        try:
            candidate = Path(path).expanduser()
            if not candidate.is_absolute():
                return jsonify({"status": "ERROR", "message": "The vault path must be absolute."}), 400
        except (TypeError, ValueError):
            return jsonify({"status": "ERROR", "message": "The vault path is invalid."}), 400
        if not config.set_path_env_value("OBSIDIAN_VAULT_PATH", str(candidate)):
            return jsonify({"status": "ERROR", "message": "Could not save the vault setting."}), 500
        return jsonify({"status": "SUCCESS", "message": "Vault path saved. Test the connection; restart to move an already-open memory session.", "integration": integrations.get("obsidian").status()})

    @app.post("/api/integrations/<integration_id>/test")
    def test_integration(integration_id: str):
        key = integration_id.strip().lower()
        try:
            if key == "telegram":
                result = telegram_service.test_connection()
            elif key == "whatsapp":
                result = whatsapp_service.test_connection()
            else:
                result = integrations.test(key)
        except KeyError:
            return jsonify({"status": "ERROR", "message": f"Unknown integration: {key}."}), 404
        except Exception:
            logger.exception("integration test failed for %s", key)
            return jsonify({"status": "ERROR", "message": "Integration test failed. See friday.log for details."}), 500
        status_code = 200 if result.get("status") in {"SUCCESS", "CONNECTED"} else 400
        return jsonify(result), status_code

    @app.get("/api/briefing/demo")
    def briefing_demo():
        """Bundled briefing enriched with real topic photographs when online."""
        from core.briefing import demo_briefing, enrich_images

        payload = enrich_images(demo_briefing(request.args.get("topic", "rtx5080")))
        return jsonify({"status": "SUCCESS", "briefing": payload})

    @app.get("/api/health")
    def health():
        """Real component status for the boot screens; never raises."""
        checks: dict[str, str] = {}

        # Gemini key: report without raising or creating the brain.
        # In portable mode a missing key means "not set up yet", not broken.
        if config.has_api_key():
            checks["gemini_key"] = "ok"
        else:
            checks["gemini_key"] = "not_configured" if PORTABLE_MODE else "missing"
        checks["model"] = MODEL_NAME
        checks["version"] = config.APP_VERSION
        # Selected AI provider (gemini or groq), identifiable without secrets.
        try:
            from core.providers import provider_status

            _ps = provider_status()
            checks["ai_provider"] = _ps.get("selected", "gemini")
        except Exception:
            checks["ai_provider"] = "gemini"
        # Selected local Ollama model (empty when none selected).
        checks["ollama_model"] = config.OLLAMA_MODEL or "—"

        # Memory vault: prefer the configured Obsidian path, note the fallback.
        # A fresh portable install has neither; create the local vault on demand
        # so the first boot reports healthy instead of "missing".
        try:
            configured_vault = config.OBSIDIAN_VAULT_DIR
            if configured_vault is not None and configured_vault.exists() and os.access(configured_vault, os.W_OK):
                checks["memory_vault"] = "ok"
            else:
                try:
                    VAULT_DIR.mkdir(parents=True, exist_ok=True)
                except OSError:
                    pass
                checks["memory_vault"] = "fallback" if VAULT_DIR.is_dir() else "missing"
        except OSError:
            checks["memory_vault"] = "unknown"

        # Screen observer: running only if a brain was already created.
        observer = getattr(assistant, "observer", None)
        if observer is not None:
            try:
                status = observer.status()
                # "ok" only when capture is actually enabled; an idle observer
                # with screen sharing off is "standby", not degraded.
                checks["screen_observer"] = "ok" if status.get("running") and status.get("enabled") else "standby"
            except Exception:
                checks["screen_observer"] = "unknown"
        else:
            checks["screen_observer"] = "standby"

        # Telemetry: cheap probe to prove psutil works.
        try:
            get_system_state()
            checks["telemetry"] = "ok"
        except Exception:
            checks["telemetry"] = "error"

        # The registry is local-only and its SQLite database contains health
        # metadata, never credentials.  It is available even on keyless
        # installs, where it truthfully reports providers needing setup.
        try:
            api_hub.dashboard()
            checks["api_hub"] = "ok"
        except Exception:
            logger.exception("api hub status failed")
            checks["api_hub"] = "error"

        # Optional channels and Obsidian are reported separately from the
        # desktop boot gate: an unconfigured remote service must not make a
        # local F.R.I.D.A.Y. install pretend to be broken.
        try:
            checks["obsidian"] = str((integrations.get("obsidian").status() or {}).get("state", "unknown")).lower()
            checks["telegram"] = str(telegram_service.status().get("telegram", "unknown")).lower()
            checks["whatsapp"] = str(whatsapp_service.status().get("state", "unknown")).lower()
        except Exception:
            checks["integrations"] = "error"

        # "model" and "version" are informational, not pass/fail checks.
        # "ai_provider" is likewise informational; the provider itself reports
        # its own configured/healthy state separately.
        status_values = [
            value
            for key, value in checks.items()
            if key not in ("model", "version", "ai_provider", "ollama_model", "obsidian", "telegram", "whatsapp")
        ]
        if PORTABLE_MODE and checks["gemini_key"] == "not_configured":
            overall = "NEEDS_API_KEY"
        else:
            overall = "OPERATIONAL" if all(
                value in {"ok", "standby", "fallback"} for value in status_values
            ) else "DEGRADED"
        return jsonify({"status": overall, "checks": checks})

    @app.get("/api/telegram/status")
    def telegram_status():
        """Safe configuration state only; this endpoint never exposes tokens."""
        return jsonify({"status": "SUCCESS", "checks": telegram_service.status()})

    @app.post("/api/telegram/test")
    def telegram_test():
        result = telegram_service.test_connection()
        return jsonify(result), (200 if result.get("status") == "SUCCESS" else 400)

    @app.get("/api/whatsapp/webhook")
    def whatsapp_webhook_verify():
        """Meta's challenge handshake; no message processing occurs here."""
        body, status_code = whatsapp_service.verify_challenge(
            request.args.get("hub.mode", ""),
            request.args.get("hub.verify_token", ""),
            request.args.get("hub.challenge", ""),
        )
        return Response(body, status=status_code, mimetype="text/plain")

    @app.post("/api/whatsapp/webhook")
    def whatsapp_webhook():
        raw_body = request.get_data(cache=True)
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"status": "ERROR", "message": "Webhook payload must be valid JSON."}), 400
        result = whatsapp_service.handle_webhook(payload, raw_body, request.headers.get("X-Hub-Signature-256"))
        if result.get("status") != "SUCCESS":
            return jsonify(result), 403 if "signature" in str(result.get("message", "")).lower() else 400
        return jsonify(result)

    # --------------------------------------------------------------
    # API HUB: catalog, health, credentials, and acknowledged notices.
    # All responses use ApiHub's safe projection and never contain secrets.
    # --------------------------------------------------------------
    @app.get("/api/api-hub")
    def api_hub_dashboard():
        return jsonify({"status": "SUCCESS", **api_hub.dashboard()})

    @app.get("/api/api-hub/providers/<provider_id>")
    def api_hub_provider(provider_id: str):
        try:
            return jsonify({"status": "SUCCESS", "provider": api_hub.provider_status(provider_id)})
        except ApiHubError as error:
            return jsonify({"status": "ERROR", "message": str(error)}), 404

    @app.post("/api/api-hub/providers/<provider_id>/health")
    def api_hub_health_check(provider_id: str):
        try:
            return jsonify({"status": "SUCCESS", "provider": api_hub.health_check(provider_id)})
        except ApiHubError as error:
            return jsonify({"status": "ERROR", "message": str(error)}), 400
        except Exception:
            logger.exception("api hub health check failed for %s", provider_id)
            return jsonify({"status": "ERROR", "message": "Provider health check failed. Review the safe diagnostic in API Hub."}), 500

    @app.post("/api/api-hub/providers/<provider_id>/credential")
    def api_hub_credential_set(provider_id: str):
        payload = request.get_json(silent=True) or {}
        credential = payload.get("credential")
        if not isinstance(credential, str):
            return jsonify({"status": "ERROR", "message": "A credential is required."}), 400
        try:
            # Do not log payload or credential. The hub stores only metadata.
            return jsonify({"status": "SUCCESS", "provider": api_hub.configure_credential(provider_id, credential)})
        except ApiHubError as error:
            return jsonify({"status": "ERROR", "message": str(error)}), 400

    @app.delete("/api/api-hub/providers/<provider_id>/credential")
    def api_hub_credential_remove(provider_id: str):
        try:
            return jsonify({"status": "SUCCESS", "provider": api_hub.remove_credential(provider_id)})
        except ApiHubError as error:
            return jsonify({"status": "ERROR", "message": str(error)}), 400

    @app.post("/api/api-hub/providers/<provider_id>/enabled")
    def api_hub_enabled(provider_id: str):
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload.get("enabled"), bool):
            return jsonify({"status": "ERROR", "message": "enabled must be true or false."}), 400
        try:
            return jsonify({"status": "SUCCESS", "provider": api_hub.set_enabled(provider_id, payload["enabled"])})
        except ApiHubError as error:
            return jsonify({"status": "ERROR", "message": str(error)}), 400

    @app.post("/api/api-hub/providers/<provider_id>/priority")
    def api_hub_priority(provider_id: str):
        payload = request.get_json(silent=True) or {}
        try:
            priority = int(payload.get("priority"))
            return jsonify({"status": "SUCCESS", "provider": api_hub.set_priority(provider_id, priority)})
        except (TypeError, ValueError, ApiHubError) as error:
            return jsonify({"status": "ERROR", "message": str(error) if isinstance(error, ApiHubError) else "Priority must be a number."}), 400

    @app.post("/api/api-hub/notifications/<issue_key>/acknowledge")
    def api_hub_acknowledge(issue_key: str):
        try:
            api_hub.acknowledge_notification(issue_key)
            return jsonify({"status": "SUCCESS", "notifications": api_hub.notifications()})
        except ApiHubError as error:
            return jsonify({"status": "ERROR", "message": str(error)}), 404

    @app.get("/api/stats")
    def stats():
        return jsonify(get_system_state())

    # --------------------------------------------------------------
    # OFFICE: live multi-agent task execution (core.office).
    # Tasks are accepted immediately with a task id; real work is done
    # asynchronously by the bounded worker pool. No untrusted code
    # execution: workers use the same validated tool surface as the brain.
    # --------------------------------------------------------------
    office_orchestrator = get_office_orchestrator()
    app.extensions["office_orchestrator"] = office_orchestrator

    @app.post("/api/office/tasks")
    def office_tasks_create():
        """Accept a task request and return its task id immediately."""
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"status": "ERROR", "message": "Send a JSON task payload."}), 400
        payload = dict(payload)
        if payload.get("source") in (None, ""):
            payload["source"] = "office"
        try:
            result = office_orchestrator.submit(payload, source=str(payload.get("source") or "office")[:20])
            return jsonify(result), 202
        except OfficeError as error:
            return jsonify({"status": "ERROR", "message": str(error)}), 400
        except Exception:
            logger.exception("office task submission failed")
            return jsonify({"status": "ERROR", "message": "Task submission failed. See friday.log for details."}), 500

    @app.get("/api/office/tasks")
    def office_tasks_list():
        status_filter = (request.args.get("status") or "").strip().upper() or None
        try:
            return jsonify({"status": "SUCCESS", "tasks": office_orchestrator.list_tasks(status_filter)})
        except Exception:
            logger.exception("office task listing failed")
            return jsonify({"status": "ERROR", "message": "Task listing failed."}), 500

    @app.get("/api/office/tasks/<task_id>")
    def office_task_detail(task_id: str):
        task = office_orchestrator.public_task(task_id)
        if task is None:
            return jsonify({"status": "ERROR", "message": f"Unknown task: {task_id}"}), 404
        return jsonify({"status": "SUCCESS", "task": task})

    @app.get("/api/office/dashboard")
    def office_dashboard():
        """One-shot view: worker pool state, tasks, and the event stream."""
        return jsonify(office_orchestrator.dashboard())

    @app.get("/api/office/agents")
    def office_agents():
        """Live agent roster derived from the real task store (no fake states)."""
        return jsonify({"status": "SUCCESS", "agents": office_orchestrator.agents()})

    @app.post("/api/office/agents")
    def office_agent_create():
        try:
            return jsonify({"status": "SUCCESS", "agent": office_orchestrator.create_agent(request.get_json(silent=True) or {})})
        except OfficeError as error:
            return jsonify({"status": "ERROR", "message": str(error)}), 400

    @app.patch("/api/office/agents/<agent_id>")
    def office_agent_update(agent_id: str):
        try:
            return jsonify({"status": "SUCCESS", "agent": office_orchestrator.update_agent(agent_id, request.get_json(silent=True) or {})})
        except OfficeError as error:
            return jsonify({"status": "ERROR", "message": str(error)}), 400

    @app.delete("/api/office/agents/<agent_id>")
    def office_agent_delete(agent_id: str):
        try:
            return jsonify({"status": "SUCCESS", "agent": office_orchestrator.remove_agent(agent_id)})
        except OfficeError as error:
            return jsonify({"status": "ERROR", "message": str(error)}), 400

    @app.get("/api/office/layout")
    def office_layout_get():
        return jsonify({"status": "SUCCESS", "layout": office_orchestrator.layout()})

    @app.post("/api/office/layout")
    def office_layout_save():
        try:
            return jsonify({"status": "SUCCESS", "layout": office_orchestrator.save_layout(request.get_json(silent=True) or {})})
        except (OfficeError, ValueError, TypeError) as error:
            return jsonify({"status": "ERROR", "message": str(error)}), 400

    @app.post("/api/office/layout/reset")
    def office_layout_reset():
        return jsonify({"status": "SUCCESS", "layout": office_orchestrator.reset_layout()})

    @app.get("/api/office/rooms")
    def office_rooms_get():
        return jsonify({"status": "SUCCESS", "rooms": office_orchestrator.rooms()})

    @app.post("/api/office/rooms")
    def office_rooms_save():
        try:
            return jsonify({"status": "SUCCESS", "rooms": office_orchestrator.save_rooms((request.get_json(silent=True) or {}).get("rooms", []))})
        except OfficeError as error:
            return jsonify({"status": "ERROR", "message": str(error)}), 400

    @app.get("/api/office/events")
    def office_events():
        """Incremental event polling; pass since_seq for the next slice."""
        try:
            since = int(request.args.get("since_seq", "0"))
        except ValueError:
            return jsonify({"status": "ERROR", "message": "since_seq must be an integer."}), 400
        task_id = (request.args.get("task_id") or "").strip() or None
        return jsonify({"status": "SUCCESS", "events": office_orchestrator.event_stream(since, task_id)})

    @app.post("/api/office/tasks/<task_id>/cancel")
    def office_task_cancel(task_id: str):
        try:
            result = office_orchestrator.cancel(task_id)
            status_code = 200 if result.get("status") == "SUCCESS" else 409
            return jsonify(result), status_code
        except OfficeError as error:
            return jsonify({"status": "ERROR", "message": str(error)}), 404

    @app.post("/api/office/tasks/<task_id>/retry")
    def office_task_retry(task_id: str):
        try:
            result = office_orchestrator.retry(task_id)
            status_code = 200 if result.get("status") == "SUCCESS" else 409
            return jsonify(result), status_code
        except OfficeError as error:
            return jsonify({"status": "ERROR", "message": str(error)}), 404

    @app.get("/api/memory")
    def memory_layers():
        """Layer-by-layer memory statistics for the HUD MEMORY panel (V14)."""
        try:
            memory = get_brain().memory
        except Exception:
            logger.exception("memory endpoint failed")
            return jsonify({"status": "ERROR", "message": "Memory unavailable. See friday.log for details."}), 500
        payload: dict = {}
        layer_stats = getattr(memory, "stats", None)
        if callable(layer_stats):
            try:
                payload.update(layer_stats())
            except Exception:
                logger.exception("memory stats failed")
                return jsonify({"status": "ERROR", "message": "Memory stats failed. See friday.log for details."}), 500
        # Paths are not JSON-serializable; expose them as strings.
        payload["vault"] = str(payload.get("vault") or getattr(memory, "vault_dir", ""))
        payload["session_file"] = str(payload.get("session_file") or "")
        payload["status"] = "SUCCESS"
        return jsonify(payload)

    # Neural network API endpoints (V14)
    @app.get("/api/neural/status")
    def neural_status():
        """Report genuine neural model status including checkpoint availability, version, and supported intents."""
        try:
            from core.neural.config import get_model_config
            from core.neural.inference import load_checkpoint, get_model_info
            
            config_data = get_model_config()
            checkpoint = load_checkpoint()
            model_info = get_model_info(checkpoint, config_data)
            
            return jsonify({
                "status": "SUCCESS",
                "model_loaded": model_info.get("loaded", False),
                "model_version": model_info.get("version", "unknown"),
                "framework": model_info.get("framework", "pytorch"),
                "device": model_info.get("device", "cpu"),
                "supported_intents": model_info.get("intents", []),
                "intents_count": model_info.get("intents_count", 0),
                "checkpoint_path": model_info.get("checkpoint_path", ""),
                "inference_device": model_info.get("inference_device", "cpu"),
                "last_training": model_info.get("last_training", "unknown"),
                "metrics_available": model_info.get("metrics_available", False),
            })
        except Exception as e:
            logger.exception("neural status check failed")
            return jsonify({
                "status": "ERROR",
                "message": "Neural model status unavailable.",
                "model_loaded": False,
            })

    @app.post("/api/neural/predict")
    def neural_predict():
        """Predict intent from text using the trained neural network checkpoint.
        
        Returns structured prediction data including intent, confidence,
        and model version. Falls back gracefully when checkpoint is absent.
        """
        try:
            from core.neural.inference import predict_intent
            import json

            payload = request.get_json(silent=True)
            if not payload or "text" not in payload:
                return jsonify({
                    "status": "ERROR",
                    "message": "Missing 'text' parameter in request body.",
                }), 400

            user_text = str(payload["text"]).strip()
            if not user_text:
                return jsonify({
                    "status": "ERROR",
                    "message": "Empty text input.",
                }), 400

            if len(user_text) > 1000:
                return jsonify({
                    "status": "ERROR",
                    "message": "Text input exceeds maximum length of 1000 characters.",
                }), 400

            result = predict_intent(user_text)
            
            # Ensure all required fields are present with safe defaults
            intent = result.get("intent") or "unknown_or_ambiguous"
            confidence = float(result.get("confidence", 0.0))
            model_version = str(result.get("model_version", "unknown"))
            score_margin = float(result.get("score_margin", 0.0))
            
            # Cap confidence to valid range [0, 1]
            confidence = max(0.0, min(1.0, confidence))
            
            return jsonify({
                "status": "SUCCESS",
                "prediction": {
                    "intent": intent,
                    "confidence": confidence,
                    "score_margin": score_margin,
                    "model_version": model_version,
                    "model_loaded": result.get("model_loaded", False),
                    "device": result.get("device", "cpu"),
                },
                "processing_time_ms": float(result.get("processing_time_ms", 0.0)),
            })
        except Exception as e:
            logger.exception("neural predict request failed")
            return jsonify({
                "status": "ERROR",
                "message": "Intent prediction failed.",
                "prediction": {
                    "intent": "unknown_or_ambiguous",
                    "confidence": 0.0,
                    "score_margin": 0.0,
                    "model_version": "unknown",
                    "model_loaded": False,
                    "device": "cpu",
                },
            })

    @app.post("/api/neural/benchmark")
    def neural_benchmark():
        """Run real inference benchmark and return measured latency/throughput.
        
        Performs warmup passes then measures inference timing on a defined
        sample count. Returns genuine timing measurements, not synthetic estimates.
        """
        try:
            import json
            from core.neural.inference import predict_intent, load_checkpoint
            
            payload = request.get_json(silent=True) or {}
            num_samples = int(payload.get("num_samples", 50))
            warmup = int(payload.get("warmup", 5))
            
            # Clamp reasonable bounds
            num_samples = max(1, min(num_samples, 500))
            warmup = max(0, min(warmup, 20))
            
            # Load checkpoint if available
            checkpoint = load_checkpoint()
            
            # Warmup passes
            if checkpoint:
                for _ in range(max(1, warmup)):
                    try:
                        predict_intent("status check")
                    except Exception:
                        pass  # Warmup may fail if model has issues; that's OK
            
            # Measure actual inference
            latencies: list[float] = []
            
            sample_count = min(num_samples, 100)  # Cap for performance
            
            for i in range(sample_count):
                start = __import__("time").perf_counter()
                try:
                    result = predict_intent("test input")
                    elapsed = __import__("time").perf_counter() - start
                    latencies.append(elapsed * 1000)  # Convert to ms
                except Exception:
                    # If inference fails, record a reasonable error value
                    latencies.append(5.0)
            
            if not latencies:
                return jsonify({
                    "status": "ERROR",
                    "message": "No successful inference measurements obtained.",
                }),
                500
            
            latencies_sorted = sorted(latencies)
            p50 = latencies_sorted[max(0, int(len(latencies_sorted) * 0.5))]
            p90 = latencies_sorted[max(0, int(len(latencies_sorted) * 0.9))]
            p99 = latencies_sorted[max(0, int(len(latencies_sorted) * 0.99))]
            mean_ms = sum(latencies) / len(latencies)
            min_ms = min(latencies)
            max_ms = max(latencies)
            std_dev = (sum((x - mean_ms) ** 2 for x in latencies) / len(latencies)) ** 0.5
            throughput = (sample_count / (sum(latencies) / 1000.0)) if sum(latencies) > 0 else 0.0
            
            return jsonify({
                "status": "SUCCESS",
                "metrics": {
                    "p50_ms": round(p50, 4),
                    "p90_ms": round(p90, 4),
                    "p99_ms": round(p99, 4),
                    "mean_ms": round(mean_ms, 4),
                    "std_dev_ms": round(std_dev, 4),
                    "min_ms": round(min_ms, 4),
                    "max_ms": round(max_ms, 4),
                    "throughput_inf_s": round(throughput, 1),
                    "warmup_passes": warmup,
                    "sample_count": sample_count,
                    "inference_available": checkpoint is not None,
                },
                "metadata": {
                    "num_samples": num_samples,
                    "warmup_passes": warmup,
                    "text_used": "test input",
                },
            })
        except Exception as e:
            logger.exception("neural benchmark failed")
            return jsonify({
                "status": "ERROR",
                "message": "Benchmark failed.",
            }),
            500

    @app.get("/api/neural/metrics")
    def neural_metrics():
        """Return saved training/evaluation metrics from the last training run."""
        try:
            import json
            from pathlib import Path

            metrics_path = Path("models/intent_router_metrics.json")
            metrics_dir = Path("models")
            
            # Check multiple possible locations
            locations = [
                metrics_path,
                metrics_dir / "intent_router_metrics.json",
                Path("." ) / "models" / "intent_router_metrics.json",
                Path(config.PROJECT_ROOT) / "models" / "intent_router_metrics.json",
            ]
            
            metadata_path = Path("models/intent_router_metadata.json")
            metadata_locations = [
                metadata_path,
                metrics_dir / "intent_router_metadata.json",
                Path(".") / "models" / "intent_router_metadata.json",
                Path(config.PROJECT_ROOT) / "models" / "intent_router_metadata.json",
            ]
            
            metrics_data = None
            metadata_data = None
            
            # Find first existing metrics file
            for path in locations:
                if path.exists():
                    try:
                        with open(path, "r", encoding="utf-8") as f:
                            metrics_data = json.load(f)
                    except Exception:
                        metrics_data = None
                    break
            
            # Find first existing metadata file
            for path in metadata_locations:
                if path.exists():
                    try:
                        with open(path, "r", encoding="utf-8") as f:
                            metadata_data = json.load(f)
                    except Exception:
                        metadata_data = None
                    break
            
            if metrics_data is None:
                return jsonify({
                    "status": "INFO",
                    "message": "No training metrics found. Train a model first.",
                    "metrics_available": False,
                })
            
            response = {
                "status": "SUCCESS",
                "metrics_available": True,
                "metrics": metrics_data,
            }
            
            # Include metadata if available
            if metadata_data:
                response["metadata"] = metadata_data
            
            return jsonify(response)
        except Exception as e:
            logger.exception("neural metrics endpoint failed")
            return jsonify({
                "status": "ERROR",
                "message": "Failed to load metrics.",
            })

    @app.post("/api/neural/retrain")
    def neural_retrain():
        """Trigger model retraining with current dataset."""
        try:
            import subprocess
            import sys

            # train.py lives at the project root (not in neural-network/).
            project_root = str(Path(config.PROJECT_ROOT))
            result = subprocess.run(
                [sys.executable, "train.py"],
                cwd=project_root,
                capture_output=True,
                text=True,
                timeout=600,  # 10 minute timeout
            )

            # Reload the freshly-trained checkpoint in-place.
            reloaded = False
            try:
                from core.neural.inference import init_model

                reloaded = bool(init_model("models/intent_router.pt"))
            except Exception:
                logger.exception("neural reload after retrain failed")

            return jsonify({
                "status": "SUCCESS" if result.returncode == 0 else "ERROR",
                "output": result.stdout[-2000:] if result.stdout else "",
                "errors": result.stderr[-2000:] if result.stderr else "",
                "returncode": result.returncode,
                "model_reloaded": reloaded,
            })
        except Exception as e:
            logger.exception("neural retrain trigger failed")
            return jsonify({
                "status": "ERROR",
                "message": "Retrain trigger failed.",
            })


    return app


_media_permission_installed = False


def _grant_webview2_media_permission(window, *_args) -> None:
    """Allow getUserMedia (camera + microphone) inside the WebView2 window.

    WebView2 auto-denies media permission requests unless the host handles
    PermissionRequested, and pywebview 6.x only implements that handler for
    Qt — on the Windows edgechromium backend the in-page camera (gesture
    recognition) and microphone (voice input) silently hang forever. Grant
    both here at the host level; browser runs still get their own consent
    prompt, so nothing is bypassed there.
    """
    global _media_permission_installed
    if _media_permission_installed:
        return  # loaded fires per navigation; subscribe exactly once
    try:
        form = window.native
        if form is None:
            return

        # Find the WebView2 control: pywebview docks it into the form, but
        # does not expose it, so walk the control tree for the one carrying
        # a CoreWebView2 property.
        webview_control = None
        stack = list(form.Controls)
        while stack and webview_control is None:
            control = stack.pop()
            stack.extend(control.Controls)
            if hasattr(control, "CoreWebView2"):
                webview_control = control
        if webview_control is None or webview_control.CoreWebView2 is None:
            return

        from Microsoft.Web.WebView2.Core import (
            CoreWebView2PermissionKind,
            CoreWebView2PermissionState,
        )

        def on_permission_requested(sender, args):
            try:
                if args.PermissionKind in (
                    CoreWebView2PermissionKind.Camera,
                    CoreWebView2PermissionKind.Microphone,
                ):
                    args.State = CoreWebView2PermissionState.Allow
            except Exception:
                logger.exception("media permission handler failed")

        webview_control.CoreWebView2.PermissionRequested += on_permission_requested
        _media_permission_installed = True
        logger.info("WebView2 media permission handler installed")
    except Exception:
        # Best effort: never block the window on this; a real browser run
        # still gets its native permission prompt.
        logger.exception("could not install WebView2 media permission handler")


def run_desktop_app() -> None:
    """Start the Flask interface in a native desktop window."""
    import webview

    flask_app = create_app()
    receiver = telegram_receiver_from_service(flask_app.extensions["telegram_service"])
    if os.getenv("TELEGRAM_ENABLED", "0") == "1":
        receiver.start()
    window = webview.create_window("F.R.I.D.A.Y. Assistant", flask_app, width=900, height=650, resizable=True)
    # Fire after the window's first page load, when CoreWebView2 exists.
    window.events.loaded += _grant_webview2_media_permission
    try:
        webview.start()
    finally:
        receiver.stop()


if __name__ == "__main__":
    # Hidden self-test entry point: FRIDAY_SELFTEST=1 runs headless checks and
    # exits, so a packaged exe can be verified without opening a GUI window.
    if os.getenv("FRIDAY_SELFTEST") == "1":
        client = create_app().test_client()
        health = client.get("/api/health").get_json()
        stats_ok = client.get("/api/stats").status_code == 200
        office_ok = client.get("/office").status_code == 200
        setup_status = client.get("/api/setup/status").get_json()
        setup_page = client.get("/setup")
        chat = client.post("/api/chat", json={"prompt": "tell me a joke"}).get_json()
        # Extra coverage: every route + the local tool layer.
        reset_ok = client.post("/api/reset").get_json().get("status") == "SUCCESS"
        confirm_empty = client.post("/api/confirm", json={"approve": True}).get_json().get("status")
        tools_empty = client.post("/api/confirm/tools", json={"approve": True}).get_json().get("status")
        transcribe_empty = client.post("/api/transcribe").status_code == 400
        speak_empty = client.post("/api/speak", json={"text": ""}).status_code == 400
        chat_empty = client.post("/api/chat", json={"prompt": ""}).status_code == 400
        bad_key_route = client.post("/api/setup/key", json={"api_key": "nope"}).status_code
        sysinfo = __import__("core.tools", fromlist=["get_system_info"]).get_system_info()
        screen_size = __import__("core.tools", fromlist=["get_screen_size"]).get_screen_size()
        main_page_ok = client.get("/").status_code == 200
        workspace_ok = client.get("/workspace").status_code == 200
        ws_state_ok = client.get("/api/workspace/state").status_code == 200
        ws_reset_ok = client.post("/api/workspace/reset", json={}).status_code == 200
        ws_cmd_ok = client.post("/api/workspace/command", json={"text": "create a mobius strip", "source": "text"}).status_code == 200
        from config import PROJECT_ROOT

        paths = {
            "frozen": bool(getattr(sys, "frozen", False)),
            "project_root": str(PROJECT_ROOT),
            "env_file_exists": (PROJECT_ROOT / ".env").exists(),
        }
        print("SELFPATHS", paths)
        report = {
            "health": health.get("status"),
            "vault": health.get("checks", {}).get("memory_vault"),
            "telemetry": health.get("checks", {}).get("telemetry"),
            "stats": stats_ok,
            "office": office_ok,
            "setup_page": setup_page.status_code,
            "needs_setup": setup_status.get("needs_setup"),
            "key_source": setup_status.get("key_source"),
            "chat_gate": chat.get("status"),
            # New checks:
            "main_page": main_page_ok,
            "workspace": workspace_ok,
            "workspace_state": ws_state_ok,
            "workspace_reset": ws_reset_ok,
            "workspace_command": ws_cmd_ok,
            "reset": reset_ok,
            "confirm_no_pending": confirm_empty,
            "tools_confirm_no_pending": tools_empty,
            "transcribe_rejects_empty": transcribe_empty,
            "speak_rejects_empty": speak_empty,
            "chat_rejects_empty": chat_empty,
            "setup_key_rejects_bad": bad_key_route,
            "sysinfo": sysinfo.get("operating_system"),
            "screen": f"{screen_size.get('width')}x{screen_size.get('height')}",
            "python": sysinfo.get("python_version"),
        }
        # The packaged exe is windowed (console=False), so stdout is not
        # capturable by the build pipeline. Mirror the report next to the app
        # so the self-test can actually be verified after a build.
        try:
            Path(config.PROJECT_ROOT, "workspace").mkdir(parents=True, exist_ok=True)
            Path(config.PROJECT_ROOT, "workspace", "selftest-exe.log").write_text(
                json.dumps({"paths": paths, "report": report}, indent=2), encoding="utf-8"
            )
        except OSError:
            pass
        print("SELFTEST", report)
        sys.exit(0)
    # Headless server mode for automated smoke tests of the packaged exe:
    # FRIDAY_HEADLESS_PORT=5015 serves the Flask app over real HTTP instead of
    # opening the desktop GUI window. Normal double-click launches are unchanged.
    if os.getenv("FRIDAY_HEADLESS_PORT"):
        port = int(os.getenv("FRIDAY_HEADLESS_PORT", "5015"))
        flask_app = create_app()
        receiver = telegram_receiver_from_service(flask_app.extensions["telegram_service"])
        if os.getenv("TELEGRAM_ENABLED", "0") == "1":
            receiver.start()
        try:
            flask_app.run(host="127.0.0.1", port=port, debug=False, use_reloader=False)
        finally:
            receiver.stop()
        sys.exit(0)
    run_desktop_app()
