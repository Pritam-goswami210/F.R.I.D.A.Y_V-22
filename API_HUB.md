# F.R.I.D.A.Y. API Hub

The API Hub is the local control plane for F.R.I.D.A.Y.'s external providers.
It separates a catalog entry (a documented possible integration) from an
implemented adapter, a configured credential, a successful health check, and
a live request. It never treats those as the same thing.

## Open the panel

1. Start F.R.I.D.A.Y. normally.
2. From the Command Center, select **API HUB** (or open `http://127.0.0.1:5055/api-hub`).
3. Use **REFRESH STATUS** to read current local metadata.

The panel does not show secret values. A masked suffix only appears after a
credential is configured. The credential entry field is cleared immediately
after a save attempt.

## Current integrations

| Provider | Capability | Credential | Adapter | Health check |
| --- | --- | --- | --- | --- |
| Google Gemini API | Chat, vision, speech, embeddings | `GEMINI_API_KEY` | Implemented | Safe model-list check |
| Vertex AI Express | Gemini alternate API surface | Shares Gemini key | Existing fallback | Checked by normal Gemini use |
| Brave Search | Web search | `BRAVE_SEARCH_API_KEY` | Implemented | One bounded search query |
| Tavily | Web search | `TAVILY_API_KEY` | Implemented | Checked by normal search; no automatic paid probe |
| Bing RSS | Web search | None | Implemented | One bounded RSS search query |
| Deepgram | TTS | `DEEPGRAM_API_KEY` | Existing voice integration | Checked by normal use |
| Telegram Bot API | Optional remote interface | `TELEGRAM_BOT_TOKEN` | Existing integration | Checked by normal use |

The other entries in the catalog are documented candidates only. They are not
silently called and are not claimed as working integrations.

## Credentials and security

On this local Windows install, the Hub preserves the existing project pattern:
known provider secrets are stored in the git-ignored `.env` file. The Hub
stores only health metadata, masked identifiers, timestamps, status, and safe
diagnostics in `data/api_hub.sqlite3`. It has no custom encryption scheme and
does not send, log, expose, or place secret values in notifications.

The API panel accepts credentials only for the fixed providers listed above.
It rejects arbitrary environment variable names and multiline secret values.
Use **REMOVE** to remove the known secret from `.env` and the running process.

## Recovery and fallback

For a request, F.R.I.D.A.Y. chooses an enabled, configured provider matching
the capability and sorted by the configurable priority (lower number first).
It skips providers that are invalid, quota-exhausted, disabled, or cooling
down. Search currently has real bounded fallback: in automatic mode it tries
Brave, Tavily, and then keyless Bing RSS when each is actually eligible.

Failures are classified from response status plus provider wording:

- `429` and explicit rate-limit messages create a cooldown, respecting
  `Retry-After` when present.
- Explicit quota messages pause the provider without guessing a reset time.
- Explicit invalid/revoked authentication messages stop reuse of that credential.
- Timeouts and server errors receive bounded retries/fallback rather than being
  mislabeled as invalid credentials.
- Repeated temporary failures open a short circuit-breaker cooldown.

Gemini retains its existing one-time retry between the supported Gemini and
Vertex API surfaces. No new keys, accounts, CAPTCHA workarounds, or free-tier
evasion are attempted. OAuth refresh is not implemented because no provider
OAuth grant/refresh token is currently configured. When a provider needs
manual action, the in-app Action Notices link to the official documentation.

## Health checks and notices

Use **TEST SAFELY** only for an implemented provider. Tests are small and
bounded; where a service has no zero-cost status endpoint, the Hub says so and
marks it for verification during its next real use rather than consuming quota
for a decorative green status. Notices are stored locally and can be
acknowledged. The same acknowledged condition stays quiet until its health
state materially changes.

Telegram remains optional and is not used for Hub notices by default because
the app has no explicit configured notification destination. The in-app panel
is the active notification channel.

## Adding a provider

1. Add a truthful entry to `core/api_catalog.json`: official documentation,
   auth type, capabilities, free-tier/rate-limit notes, and `implemented:false`.
2. Add a dedicated adapter and bounded health check in `core/api_hub.py`.
3. Add the capability to the caller only after the adapter has tests.
4. If a secret is needed, add it to the fixed allow-list in `config.py`, the
   `.env.example` template, redaction tests, and the panel policy. Never add a
   secret to the catalog or source code.
5. Mark the provider implemented only after the real adapter exists.

## Testing

Run the API Hub unit tests with:

```powershell
python -m unittest tests.test_api_hub -v
```

Run the existing application suite with:

```powershell
python -m unittest discover -s tests -q
```

Unit tests use mock HTTP responses and temporary SQLite databases. Live health
checks occur only when you explicitly select **TEST SAFELY** in the local panel
or when the matching normal feature makes a real request.
