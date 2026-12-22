# F.R.I.D.A.Y. Office integration map

This map records the implementation that is present in this project. The Office is a view and control surface over the same local application, not a second web application.

## Runtime path

```text
Browser HUD / Office page
        |
        +--> POST /api/chat
        |       |
        |       +--> app.py -> FridayBrain.think()
        |       |       +--> confirmation gate
        |       |       +--> core.tools / core.web / memory
        |       |       +--> normal response path
        |       |
        |       +--> core.office external-task bridge (tracking only)
        |
        +--> POST /api/office/tasks
                |
                +--> OfficeOrchestrator.submit()
                        +--> TaskStore: data/office_tasks.json
                        +--> bounded scheduler thread
                        +--> core.web.search_web
                        +--> core.tools workspace/vault readers
                        +--> deterministic report + verification
```

## Authoritative components

- `app.py:create_app()` owns Flask routes, the shared `AsyncLoop`, the desktop `FridayBrain`, and the singleton Office orchestrator extension.
- `core/brain.py:FridayBrain` owns normal chat history, memory writes, tool execution, and user/tool confirmation gates.
- `core/office.py:OfficeOrchestrator` owns Office-submitted task records, lifecycle transitions, bounded execution, cancellation, retry, restart recovery, and the dashboard roster.
- `core/office.py:TaskStore` persists task records in `data/office_tasks.json`; `JsonStore` persists agent, layout, and room configuration in the existing `data/` directory.
- Chat work-shaped requests are mirrored with `begin_external_task()` and `update_external_task()`. The bridge never executes a second copy of a chat command.

## Office HTTP surface

- `POST /api/office/tasks` accepts an Office task and returns a stable task ID immediately.
- `GET /api/office/dashboard` returns persisted tasks, live worker counts, the derived roster, analytics, and event history.
- `GET /api/office/events?since_seq=...` returns incremental event data.
- `POST /api/office/tasks/<id>/cancel` and `/retry` control supported lifecycle transitions.
- `GET/PATCH/POST/DELETE /api/office/agents...` manage persistent profiles without granting unrestricted tools.
- `GET/POST /api/office/layout` and `/rooms` persist the presentation configuration.

## Browser-to-Office data flow

`templates/office.html` loads `office-api.js`, `office-scene.js`, `office-ui.js`, and `office.js`. The controller refreshes one dashboard snapshot on a bounded interval, applies real status changes to the pixel scene, and keeps layout/room/profile actions on validated backend routes. The canvas animation is local presentation only; it does not create task events.

## Safety and recovery boundaries

- Core chat confirmation remains in `FridayBrain`; Office task submission does not bypass it.
- Office workers call only existing validated local/web/vault readers and the configured web search provider; they do not execute arbitrary shell code.
- Cancellation is persisted immediately and worker writes stop at stage boundaries.
- Running Office tasks are marked failed with an interruption reason during restart recovery.
- The Office does not expose credentials or fabricate tool output, progress percentages, social events, or terminal logs.
