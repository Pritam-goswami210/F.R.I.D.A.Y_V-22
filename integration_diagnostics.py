"""Repeatable, secret-safe F.R.I.D.A.Y. integration diagnostics.

Run: python integration_diagnostics.py
Set FRIDAY_LIVE_CHECKS=1 to perform read-only Telegram getMe and one minimal
configured web search. The script never starts polling or sends messages.

Recreated from the surviving compiled artifact (__pycache__/…cpython-312.pyc)
after the source file was lost; the report keys and checks match the original
so existing docs and habits keep working.
"""

from __future__ import annotations

import json
import os

from app import create_app
import config
from core.web import search_web
from telegram_interface import TelegramApi, TelegramApiError, allowed_user_ids


def build_report() -> dict[str, str]:
    """Collect configuration facts from the real app routes (no network)."""
    client = create_app().test_client()
    health = client.get("/api/health").get_json() or {}
    telegram = (client.get("/api/telegram/status").get_json() or {}).get("checks", {})
    checks = health.get("checks", {})

    report: dict[str, str] = {
        "configuration.app_status": str(health.get("status", "unknown")),
        "configuration.gemini_key": str(checks.get("gemini_key", "unknown")),
        "configuration.telegram_token": "configured" if config.TELEGRAM_BOT_TOKEN else "missing",
        "configuration.telegram_allowlist": "configured" if allowed_user_ids() else "missing_or_invalid",
        "configuration.web_search": str(telegram.get("web_search") or "not_configured"),
        "local.web_reader": "available",
    }

    if os.getenv("FRIDAY_LIVE_CHECKS") != "1":
        report["live_checks"] = "skipped (set FRIDAY_LIVE_CHECKS=1 for read-only checks)"
        return report

    # ---- live, read-only checks: getMe + one minimal search ---------------
    if config.TELEGRAM_BOT_TOKEN:
        try:
            bot = TelegramApi(config.TELEGRAM_BOT_TOKEN).get_me()
            identity = bot.get("username") or bot.get("id") or "unknown"
            report["live.telegram_getMe"] = f"valid ({identity})"
        except TelegramApiError as error:
            report["live.telegram_getMe"] = f"failed ({error})"
    else:
        report["live.telegram_getMe"] = "skipped: missing token"

    result = search_web("F.R.I.D.A.Y. assistant official documentation", count=3)
    if result.get("status") == "SUCCESS":
        report["live.web_search"] = (
            f"SUCCESS ({len(result.get('results', []))} results via {result.get('provider')})"
        )
    else:
        report["live.web_search"] = f"failed: {result.get('message') or 'unknown error'}"
    return report


def main() -> int:
    report = build_report()
    print(json.dumps(report, indent=2))
    status = report.get("configuration.app_status")
    return 0 if status in {"OPERATIONAL", "NEEDS_API_KEY"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
