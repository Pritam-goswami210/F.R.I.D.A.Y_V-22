"""Pluggable text-to-speech providers for Friday.

Voice Studio is wired here as the first provider. The ``/api/speak`` route in
``app.py`` keeps its existing Deepgram -> Gemini -> browser fallback chain and
delegates to this module when the Voice Studio provider is selected, so
another TTS provider can be added later by subclassing :class:`TTSProvider`
and updating :func:`get_tts_provider`.
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import tempfile
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Tuple

import config


class TTSProviderError(RuntimeError):
    """Raised when a TTS provider cannot produce usable audio."""


class TTSProvider(ABC):
    """Abstract text-to-speech provider.

    ``synthesize`` returns ``(audio_bytes, mime_type)``. Implementations must
    not block the caller: run any blocking work (subprocess, file I/O) in a
    thread via the running event loop.
    """

    @abstractmethod
    async def synthesize(self, text: str) -> Tuple[bytes, str]:
        """Synthesize ``text`` to audio.

        Returns ``(audio bytes, mime type)`` such as ``("audio/wav", ...)``.
        """


class VoiceStudioTTS(TTSProvider):
    """Local Voice Studio TTS via the installed ``voicestudio speak`` CLI.

    Connects to the already-running Voice Studio backend on this machine and
    renders text with the preinstalled Teacher voice. Each call spawns one
    short-lived CLI process, writes a temp WAV, reads it back, and deletes
    the temp file, so no synthesis state lingers between requests.
    """

    def __init__(self) -> None:
        self.cli = config.voicestudio_cli_path()
        self.voice = config.voicestudio_voice_id()
        self.timeout = config.VOICE_STUDIO_TTS_TIMEOUT_SECONDS

    async def synthesize(self, text: str) -> Tuple[bytes, str]:
        if not self.cli or not os.path.exists(self.cli):
            raise TTSProviderError("Voice Studio CLI not found")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._synthesize_sync, text)

    def _synthesize_sync(self, text: str) -> Tuple[bytes, str]:
        fd, out_path = tempfile.mkstemp(suffix=".wav", prefix="friday-tts-")
        os.close(fd)
        try:
            # `text` is passed as a separate argv element (no shell), so
            # spaces and quotes are handled safely.
            cmd = [
                self.cli,
                "speak",
                "--voice",
                self.voice,
                "-o",
                out_path,
                "--overwrite",
                text,
            ]
            proc = subprocess.run(cmd, capture_output=True, timeout=self.timeout)
            if proc.returncode != 0:
                detail = (proc.stderr or b"").decode("utf-8", "replace").strip()
                detail = detail or f"exit code {proc.returncode}"
                raise TTSProviderError(f"Voice Studio speak failed: {detail}")
            data = Path(out_path).read_bytes()
            if not data:
                raise TTSProviderError("Voice Studio returned empty audio")
            return data, "audio/wav"
        finally:
            try:
                os.unlink(out_path)
            except OSError:
                pass  # temp file best-effort cleanup


def get_tts_provider() -> TTSProvider | None:
    """Return the Voice Studio TTS provider when enabled, else None.

    None means "use Friday's existing TTS chain" (Deepgram / Gemini).
    """
    if not config.voicestudio_tts_enabled():
        return None
    return VoiceStudioTTS()
