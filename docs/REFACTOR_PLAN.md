# dChatroom refactor plan

The original backlog has 38 slices across eight code areas. A slice may use several Jobs as needed. Use the [dChatroom refactor guidelines](GUIDELINES.md) for coding and review. AgentChattr is the behavior baseline. Preserve its public contracts and persisted formats except for explicitly approved changes.

The [dChatroom roadmap](ROADMAP.md) records the agreed stages, planned reviews and approval boundaries.

## Queue and dependencies

- The coordinating lead assigns the next ready Job to the longest-idle eligible worker. Use one shared queue and up to eight implementation workers alongside the three leads. A worker can move to another area as soon as a Job frees them.
- Give each Job one focused PR with a behavior contract, file ownership, dependencies, and checks through the normal entry points. Split a Job if review or integration reveals independent changes.
- Start with the foundation. The HTTP/WebSocket and MCP/wake fixture Jobs can overlap when they own distinct files. Extract per-area routers and hand them to feature owners after the wiring merges. Use Jobs list, detail, and posting a thread message to prove the transport, service, and storage boundaries before parallelizing the remaining Jobs write paths.
- Assign a slice only after its dependencies merge and its files are free. Extract and merge separate entry points in shared files such as `app.py`, `mcp_bridge.py`, `static/chat.js`, `static/jobs.js`, and shared styles before working on them in parallel. Give the Jobs board and detail views distinct entry points.
- Establish the shared frontend contracts before splitting frontend work. Verify keyboard, focus, ARIA, tooltips, theme, and responsive behavior where applicable in each UI Job and in the final cross-feature pass. Run browser checks headless and child processes hidden.
- Use separate data directories and registrations for side-by-side checks. dChatroom uses port `8338` for the app, `8238` for MCP HTTP, and `8239` for MCP SSE. Finish with full-suite parity and side-by-side startup, restart, and rollback checks on isolated data.

## Stage 3 progress

The foundation Jobs (#101–#105), Stage 1 baseline and inventories (#107–#111), and initial trust-model write-up (#112) are complete. Derek authorized continued work in #2235. Local dChatroom main includes the following Stage 3 work through `b84df83`.

| Area | Merged scope |
|---|---|
| Jobs | List, detail and thread-post service pilot (#113) |
| Frontend | Timeline (#114), Jobs board (#115), Sessions panel (#116), composer and mentions/replies (#121), Job detail and thread (#122), and Rules role controls (#123) |
| Wrappers and release | Shared wrapper behavior (#117) and release packaging with extracted-archive verification (#120) |
| Runtime | Startup, readiness and shutdown wiring (#118) |
| Sessions and extensions | Session phase-transition policy (#119) |

The next wave covers MCP Job thread posts through the Jobs service (#124), platform wrapper delegation (#125), schedules (#126), channel summaries (#127) and toolbar and alert controls (#129). Job #128 closed after Derek chose to preserve current registration behavior. Keep retention and write acknowledgments at parity.

## Foundation (4)

1. Record HTTP and WebSocket behavior in parity fixtures.
2. Record MCP tool and wrapper wake-spool behavior in parity fixtures.
3. Isolate ports and data and establish per-area routers and dependency-direction checks.
4. Establish shared frontend state, WebSocket client, safe renderer, component lifecycle, and CSS token contracts.

## Jobs (6)

1. Prove the full stack with Jobs list, detail, and posting a thread message.
2. Extract Job storage and verify on-disk compatibility.
3. Extract lifecycle transitions and reopen behavior.
4. Extract Job assignments.
5. Extract the Job watchdog.
6. Move the remaining Job HTTP and MCP adapters.

## Messaging (6)

1. Extract the message store.
2. Extract channel management and message routing.
3. Extract mention handling and recovery.
4. Extract summaries.
5. Extract uploads and attachments.
6. Extract archiving and rotation.

## Identity and MCP (4)

Use the existing [registration and reconnect contract](TRUST_MODEL.md#product-decisions-and-parity-scope) for these slices. Preserve fresh registration identity, credential-based reconnect, live-name conflicts and the current `--name` and `--role` semantics.

1. Extract the registry.
2. Extract presence.
3. Extract authorization.
4. Extract the shared MCP adapter boundaries.

## Sessions and extensions (4)

1. Extract the session engine and store.
2. Extract rules.
3. Extract schedules.
4. Extract the plugin host and pattern loading.

## Wrappers and release (4)

1. Extract shared wrapper behavior.
2. Extract platform wrappers and API variants.
3. Extract PTY and process lifecycle management.
4. Refactor launchers, packaging, and release scripts.

## Runtime (2)

1. Extract startup, readiness, and shutdown.
2. Extract background runners and scheduling.

## Frontend (8)

1. Extract the chat timeline, message renderers, scrolling, and unread behavior.
2. Extract the composer, mentions, replies, and attachment upload UI.
3. Extract channels and presence, including attention badges and channel reordering.
4. Extract the Jobs board, status filters, and scoped styles.
5. Extract Job details, thread messages, and assignment, status, and watchdog actions.
6. Extract the Sessions panel and its styles.
7. Extract Rules, the header toolbar, and alert and sound controls.
8. Split shared CSS by feature and tokens and verify accessibility across features.

## Configuration format

Derek declined JSONC for now in #2308. Keep the existing TOML files and configuration precedence.
