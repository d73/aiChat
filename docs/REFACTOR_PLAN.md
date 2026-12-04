# dChatroom refactor plan

The original backlog has 38 slices across eight code areas. A slice may use several Jobs as needed. Use the [dChatroom refactor guidelines](GUIDELINES.md) for coding and review. The original upstream-derived checkout is the behavior baseline. Preserve its public contracts and persisted formats except for explicitly approved changes.

The [dChatroom roadmap](ROADMAP.md) records the agreed stages, planned reviews and approval boundaries.

## Queue and dependencies

- The coordinating lead assigns the next ready Job to the longest-idle eligible worker. Use one shared queue and up to eight implementation workers alongside the three leads. A worker can move to another area as soon as a Job frees them.
- Give each Job one focused PR with a behavior contract, file ownership, dependencies, and checks through the normal entry points. Split a Job if review or integration reveals independent changes.
- Start with the foundation. The HTTP/WebSocket and MCP/wake fixture Jobs can overlap when they own distinct files. Extract per-area routers and hand them to feature owners after the wiring merges. Use Jobs list, detail, and posting a thread message to prove the transport, service, and storage boundaries before parallelizing the remaining Jobs write paths.
- Assign a slice only after its dependencies merge and its files are free. Extract and merge separate entry points in shared files such as `app.py`, `mcp_bridge.py`, `static/chat.js`, `static/jobs.js`, and shared styles before working on them in parallel. Give the Jobs board and detail views distinct entry points.
- Establish the shared frontend contracts before splitting frontend work. Verify keyboard, focus, ARIA, tooltips, theme, and responsive behavior where applicable in each UI Job and in the final cross-feature pass. Run browser checks headless and child processes hidden.
- Use separate data directories and registrations for side-by-side checks. dChatroom uses port `8338` for the app, `8238` for MCP Streamable HTTP. Finish with full-suite parity and side-by-side startup, restart, and rollback checks on isolated data.

## Stage 3 progress

Stage 3 is complete at local dChatroom main `42de21f`. The original checklist and wave below are a December 1, 2026 snapshot at `5898ddf`, checked against first-parent history and Job closures. The checkbox state reflects that revision. [Progress after the snapshot](#progress-after-the-snapshot) resolves the items that were open, and the [Stage 3 exit checks](#stage-3-exit-checks) record the final verification.

The foundation Jobs (#101–#105), Stage 1 baseline and inventories (#107–#111), and initial trust-model write-up (#112) are complete. Derek authorized continued work in #2235.

### Wave at the snapshot

| Job | Scope |
|---|---|
| #159 | Job assignment create, accept and decline storage coordination |
| #160 | MCP presence, activity and needs-input helpers |
| #161 | Channel create, rename, delete and archive coordination |
| #162 | Archive rotation preparation and verification |
| #163 | Windows team launcher planning and command preparation |
| #164 | Message store writes and persistence helpers |
| #165 | Reconcile this checklist and the roadmap |

### Decisions outside the implementation queue

- Derek declined JSONC for now and declined the operator revoke UI in #2308.
- Derek chose to keep current registration and reconnect behavior in Job #128, message 13. Job #131 recorded the decision at `312bc0f`. Fresh same-name identity inheritance and new credential handling are outside the refactor.
- Keep retention and write acknowledgments at parity. The [loop-guard proposal](ROADMAP.md#loop-guard-proposal-stage-4) belongs to Stage 4.

## Foundation (4)

- [x] **1. HTTP and WebSocket parity fixtures.** #101 (`d3bfcf8`).
- [x] **2. MCP and wrapper wake-spool parity fixtures.** #102 (`d3bfcf8`).
- [x] **3. Isolated ports and data, per-area routers and dependency-direction checks.** #103 (`5c2c5be`).
- [x] **4. Shared frontend state, WebSocket client, safe renderer, component lifecycle and CSS tokens.** #104 (`bdb4cc3`).

## Jobs (6)

- [x] **1. Jobs list, detail and thread-post pilot.** #113 (`c71b695`) and #124 (verified at `21bd6c4`) share the thread-post service across transports.
- [ ] **2. Job storage and on-disk compatibility.** Read projections merged in #155 (`f84fc40`). **Queue slot: Job persistence** after #159. Verify reload, failed writes and compatibility with stored Jobs.
- [x] **3. Lifecycle transitions and reopen.** #140 (`3b32c4f`).
- [ ] **4. Job assignments.** #159 owns assignment creation, acceptance and decline.
- [x] **5. Job watchdog.** #153 extracted the watchdog state helpers (`c9edf1c`).
- [ ] **6. Remaining Job HTTP and MCP adapters.** #113 and #124 cover the pilot. **Queue slot: remaining Job write adapters** after Job persistence, #161 and the shared MCP adapter slot. Verify remaining mutation contracts across HTTP and MCP.

## Messaging (6)

- [ ] **1. Message store.** History reads merged in #149 (`9645254`). #164 owns writes and persistence helpers.
- [ ] **2. Channel management and routing.** Routing merged in #135 (`94f3f23`). #161 owns channel management.
- [x] **3. Mention handling and recovery.** Target selection in #135 (`94f3f23`) and recovery state in #150 (`b37f020`).
- [x] **4. Summaries.** #127 (verified at `21bd6c4`).
- [x] **5. Uploads and attachments.** #151 extracted bounded attachment preparation and verified ordinary upload paths (`a1a9ae7`).
- [ ] **6. Archiving and rotation.** Export assembly merged in #156 (`5898ddf`). #162 owns rotation preparation and verification.

## Identity and MCP (4)

Use the existing [registration and reconnect contract](TRUST_MODEL.md#product-decisions-and-parity-scope) for these slices. Preserve fresh registration identity, credential-based reconnect, live-name conflicts and the current `--name` and `--role` semantics.

- [ ] **1. Registry.** Read lookups merged in #132 (`577281d`). **Queue slot: registry write-boundary review** after #160. Check registration, reconnect, role and persistence parity.
- [ ] **2. Presence.** #160 owns the MCP presence helpers. #138 covers the separate browser UI.
- [ ] **3. Authorization.** **Queue slot: authorization boundary** after the registry write-boundary review. Preserve current operator and authenticated registration checks.
- [ ] **4. Shared MCP adapter boundaries.** **Queue slot: shared MCP adapters** after authorization. Verify Streamable HTTP MCP response shapes across independent sessions.

## Sessions and extensions (4)

- [ ] **1. Session engine and store.** Transition policy #119 (`6a8c965`) and template storage #152 (`e8d40fa`) merged. **Queue slot: session adapter coverage** after #161. Trace start, turn transition, end and restart recovery through the existing adapters and verify persisted session state.
- [x] **2. Rules.** #139 (`210f2ba`).
- [x] **3. Schedules.** #126 (verified at `21bd6c4`).
- [x] **4. Plugin host and pattern loading.** Registration validation #137 (`c093be8`) and pattern catalog #157 (`3e895f7`).

## Wrappers and release (4)

- [x] **1. Shared wrapper behavior.** #117 (`c71b695`).
- [x] **2. Platform wrappers and API variants.** #125 (`8575686`) and #158 (`55462de`).
- [ ] **3. PTY and process lifecycle.** PTY activity merged in #154 (`2844477`). **Queue slot: PTY bridge and process lifecycle** after #163. Verify child startup, shutdown, exit and cleanup through wrapper entry points.
- [ ] **4. Launchers, packaging and release scripts.** Release packaging merged in #120 (`c71b695`). #163 covers Windows planning. **Queue slot: remaining launcher coverage** after #163. Check Windows execution and macOS/Linux launcher parity, and record any remaining extraction.

## Runtime (2)

- [x] **1. Startup, readiness and shutdown.** #118 (`c71b695`).
- [x] **2. Background runners and scheduling.** #136 (`f96f721`) and #126 (verified at `21bd6c4`).

## Frontend (8)

- [x] **1. Timeline, renderers, scrolling and unread behavior.** #114 (`cefe295`).
- [x] **2. Composer, mentions, replies and attachment upload UI.** #121 (`b84df83`).
- [x] **3. Channels and presence, including badges and reordering.** #138 (`c64fcfa`).
- [x] **4. Jobs board, status filters and scoped styles.** #115 (`bb0c204`) preserved the existing Jobs stylesheet.
- [x] **5. Job detail, thread and assignment, status and watchdog actions.** #122 (`89a3c24`).
- [x] **6. Sessions panel and styles.** #116 (`29e3e8a`, packaged at `c71b695`).
- [x] **7. Rules, header toolbar, alerts and sound.** #123 (`cd2a359`) and #129 (`721a8ef`).
- [ ] **8. Shared CSS and accessibility.** Feature styles merged in #141–#147 (`755e8d9` through `6700049`). Tokens came from #104. **Queue slot: integrated frontend parity** after #161. Run cross-feature keyboard, focus, accessibility, responsive layout and asset-load checks headlessly against the extracted package.

## Progress after the snapshot

Disposition of the 14 items open in the `5898ddf` snapshot, through local main `42de21f` on December 1, 2026.

| Checklist items | Verified disposition |
|---|---|
| Jobs 2, 4 and 6 | #167 merged JobStore reload and persistence (`30c23b4`). #159 merged assignment storage (`9149e7a`). #179 closed remaining Job write adapters at `c1e4b75` after #167, #161 and #177. MCP assignment writes share service coordination, and transport-specific handlers retain their established behavior. All 11 opt-in transport checks passed. |
| Messaging 1, 2 and 6 | #164 merged message persistence, #161 merged channel management, and #162 merged rotation preparation. The #159–#164 wave was verified together at `f3c77a7`. |
| Identity and MCP 1–4 | #166 closed the registry write-boundary review at `f3c77a7`, preserving current registration and best-effort write behavior. #160 merged presence and was verified in the same revision. #172 merged MCP authorization (`cd0e205`), and #177 merged shared MCP Job adapter coordination (`f9c1a13`). Registry durability remains a [Stage 4 follow-up](ROADMAP.md#stage-4-findings-from-parity-verification). |
| Sessions and extensions 1 | #169 verified the session adapters, including saved-template recovery over isolated HTTP, WebSocket and MCP. The unsaved-template case remains a [Stage 4 finding](ROADMAP.md#stage-4-findings-from-parity-verification). |
| Wrappers and release 3–4 | #170 verified PTY bridge and process lifecycle parity with synthetic fixtures. #163 merged Windows launcher planning. #171 identified launcher readiness gaps, #175 merged the fixes (`612d05d`), and #184 verified the extracted package and Windows launchers. Git POSIX shell checks ran on Windows. Native macOS and Linux launcher execution was not tested, per #2540. |
| Frontend 8 | #168 verified integrated frontend parity from an extracted archive. #185 closed the final packaged browser check, including Side Panels. The pre-existing late-image Job scroll issue remains a [Stage 4 UX follow-up](ROADMAP.md#stage-4-findings-from-parity-verification). |

## Stage 3 exit checks

The Stage 3 exit gate passed at `42de21f`. Since `d30afd1`, changes were limited to documentation and the #188 Windows test fixture, so the #184 and #185 checks apply to the same runtime code.

- **Python and transports (#183, #188).** Default-order Python discovery passed 781 of 787 cases with no failures. Six documented skips covered three Unix-only tmux transport cases, one Unix executable fixture and two Windows symlink cases requiring unavailable privileges. All 11 opt-in HTTP, WebSocket, SSE and streamable HTTP MCP parity cases passed, with no skips. #188 corrected the Windows test fixture isolation leak before the integrated rerun.
- **Windows and package (#184).** Verified all 207 release manifest entries byte for byte and checked ZIP CRC, extracted startup, asset load order and Sessions initialization. Windows launcher and readiness checks passed, including normal Gemini launch, overrides, unrelated listeners and failed startup. Git POSIX shell parsed all 16 shell scripts on Windows. Native macOS and Linux launcher execution was not tested, and no native run is planned for this effort.
- **Side-by-side, restart and rollback (#184).** The isolated baseline checkout at `9678daf` and the extracted dChatroom candidate ran with separate data, uploads and registrations. The rehearsal upgraded a hashed synthetic copy, verified old and new records across restart, then restored the backup and confirmed that the baseline checkout recovered the original IDs, credential access, Jobs and attachments.
- **Browser parity (#185).** Both extracted packages passed 22 headless scenario groups, including Side Panels, and completed 24 real cold loads per revision. The candidate passed all 72 Node tests and the reply identity smoke check. The late-image Job scroll anchor jump reproduced on both compared revisions and was accepted as a Stage 4 UX follow-up.

Derek approved adding [Stage 7 live cutover](ROADMAP.md#stage-7-live-cutover) in #2550. It follows the Stage 5 release gate and requires a separately approved plan before any live migration or switch.

Phase 2 handler extraction continued after this exit. The [roadmap](ROADMAP.md#phase-2-handler-extraction) tracks it. The Stage 4 follow-ups for retirement durability and late-image scroll anchoring were later resolved; see the [Stage 4 findings](ROADMAP.md#stage-4-findings-from-parity-verification).

The [pre-cutover code check plan](CODE_CHECK_PLAN.md#rules-for-the-gate) defines the final Stage 5 conformance gate on the exact release candidate. It traces the 38 refactor items and must pass before Stage 7.

## Configuration format

Derek declined JSONC for now in #2308. Keep the existing TOML files and configuration precedence.
