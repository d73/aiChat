# dChatroom refactor plan

The backlog has 38 small Jobs across eight code areas. Use the [dChatroom refactor guidelines](GUIDELINES.md) for coding and review. AgentChattr is the behavior baseline. Preserve its public contracts and persisted formats during parity work.

The [dChatroom roadmap](ROADMAP.md) records the agreed stages, planned reviews and approval boundaries.

## Queue and dependencies

- The coordinating lead assigns the next ready Job to the longest-idle eligible worker. Use one shared queue and up to eight implementation workers alongside the three leads. A worker can move to another area as soon as a Job frees them.
- Give each Job one focused PR with a behavior contract, file ownership, dependencies, and checks through the normal entry points. Split a Job if review or integration reveals independent changes.
- Start with the foundation. The HTTP/WebSocket and MCP/wake fixture Jobs can overlap when they own distinct files. Extract per-area routers and hand them to feature owners after the wiring merges. Use Jobs list, detail, and posting a thread message to prove the transport, service, and storage boundaries before parallelizing the remaining Jobs write paths.
- Assign a slice only after its dependencies merge and its files are free. Extract and merge separate entry points in shared files such as `app.py`, `mcp_bridge.py`, `static/chat.js`, `static/jobs.js`, and shared styles before working on them in parallel. Give the Jobs board and detail views distinct entry points.
- Establish the shared frontend contracts before splitting frontend work. Verify keyboard, focus, ARIA, tooltips, theme, and responsive behavior where applicable in each UI Job and in the final cross-feature pass. Run browser checks headless and child processes hidden.
- Use separate data directories and registrations for side-by-side checks. dChatroom uses port `8338` for the app, `8238` for MCP HTTP, and `8239` for MCP SSE. Finish with full-suite parity and side-by-side startup, restart, and rollback checks on isolated data.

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

## Deferred follow-up

**Job 39 — JSONC for hand-edited config. Deferred pending approval.** Revisit the decision after all 38 refactor Jobs are complete, parity is signed off, and cutover is complete. The proposal is for `config_loader.py` to read `config.jsonc` and `config.local.jsonc` using a shared parser that meets the template's dependency rules, preserve `AGENTCHATTR_*` environment overrides, and fall back to the existing TOML files for one release. The user would own both JSONC files. A versioned one-time migration would create them, they would have no expiry, and the user could remove them after the old TOML files are retired. Verify conversion, precedence, environment overrides, and migration retries on a copy of the config. Keep the original TOML files intact for rollback.
