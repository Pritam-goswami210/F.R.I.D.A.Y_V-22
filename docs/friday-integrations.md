# F.R.I.D.A.Y. integrations and connectivity map

This is the project’s current integration boundary. The Office is a view over
the same task records used by the assistant; it is not a second assistant.

## Command flow

```text
Web HUD / Office / Telegram / WhatsApp webhook
        -> app.py channel route or adapter
        -> FridayBrain (conversation, planning, permission gates, memory)
        -> core.tools / core.web / approved integration adapter
        -> result + audit event
        -> originating channel and Office external-task record
```

The Office-owned path is:

```text
POST /api/office/tasks
        -> OfficeOrchestrator
        -> TaskStore (data/office_tasks.json)
        -> bounded worker pool and real local/web tools
        -> verification, retry/cancel, persisted task events
        -> GET /api/office/dashboard and /api/office/events
```

## Responsibilities and important files

| Responsibility | Implementation |
| --- | --- |
| Core interpretation and approval | `core/brain.py:FridayBrain` |
| Office task engine | `core/office.py:OfficeOrchestrator` and `TaskStore` |
| Local tool registry | `core/tools.py:available_tools` and `tool_declarations` |
| Tool risk vocabulary | `core/integrations.py:ToolPermissionRegistry` |
| Shared integration health | `core/integrations.py:IntegrationRegistry` |
| Layered memory | `memory/layered.py:LayeredMemory` and `memory/store.py:MemoryStore` |
| Web search and page reading | `core/web.py` |
| Telegram adapter | `telegram_interface.py` |
| Official WhatsApp adapter | `whatsapp_interface.py` |
| Web and settings routes | `app.py` |
| Office UI and live polling | `templates/office.html`, `static/js/office*` |

## Memory and Obsidian

`LayeredMemory` remains the brain’s source of truth. Its Markdown vault is
compatible with Obsidian and is supplemented by the bounded working window,
local state database, and semantic index. `ObsidianAdapter` adds explicit
vault operations without replacing that existing facade:

- search by filename and text;
- read, create, append, and explicitly selected-section updates;
- daily notes and approved task summaries;
- safe `obsidian://open` URI generation;
- path traversal protection, atomic writes, and local note backups.

`OBSIDIAN_VAULT_PATH` is only used when explicitly configured. Without it,
the project-local `vault/` fallback continues to support existing memory, but
the Obsidian integration is reported as `NOT_CONFIGURED`. The connection test
performs a temporary local write/read/delete round trip.

## Channels

Telegram uses the existing Bot API adapter and per-chat `FridayBrain` sessions.
Authorized text requests are mirrored into the Office as external tasks and
are not dispatched a second time. Update IDs are deduplicated in memory and
the allowlist fails closed. `/api/telegram/test` performs a read-only `getMe`
probe.

WhatsApp is a separate official Cloud API adapter. It supports setup status,
Meta webhook verification, HMAC signature validation, authorized text messages,
message-ID deduplication, same-core routing, and text replies. It does not
automate personal WhatsApp clients or scrape browser sessions. A public HTTPS
webhook, Meta business setup, and user-supplied credentials are still needed
for live delivery.

All channel messages carry a channel-specific conversation ID, sender, message
ID, timestamp where supplied, and channel metadata in the Office external task
record. Channel conversations remain isolated; cross-channel memory is only
the existing explicit local memory policy.

## Settings and health

- `GET /api/integrations` exposes non-secret capability and health metadata.
- `POST /api/integrations/{id}/test` runs the relevant safe connection test.
- `POST /api/integrations/obsidian/configure` stores an explicitly selected
  absolute vault path.
- `GET /api/telegram/status` and `POST /api/telegram/test` report/test Telegram.
- `GET/POST /api/whatsapp/webhook` implements the official challenge and event
  boundary.

Secrets remain in the local ignored `.env` configuration. No token or access
credential is returned by these routes or written to logs.

## Honest limitations

The project can verify local Obsidian I/O immediately. Telegram can be live
only when its token, polling choice, and numeric allowlist are configured.
WhatsApp cannot be declared connected until Meta credentials, verification,
allowlisted senders, and a public HTTPS webhook have been supplied and a real
Cloud API test succeeds. Search uses the existing configured provider and
reports provider failures as failures; it never turns a failed search into
verified research.
