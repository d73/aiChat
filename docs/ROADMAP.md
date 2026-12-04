# dChatroom roadmap

The [refactor plan](REFACTOR_PLAN.md) defines the 38 refactor slices, and the [coding guidelines](GUIDELINES.md) apply across the work. Derek authorized the team in #2235 to continue through the roadmap after foundation. Individual slices follow their dependencies and the applicable design and release gates.

## Stages

Claude, daVinci and Prime agreed on the sequence. Make identity and data decisions before refactoring the code that depends on them.

1. **Baseline.** Capture parity and representative performance for HTTP, WebSocket, MCP and wrappers. Set release checks for side-by-side operation, backup, restore and rollback.
2. **Security and data decisions.**
   - Job #128, message 13, supersedes #2324 and preserves current registration behavior. A fresh launch under a reused name gets a new identity. An existing wrapper reconnects with its current credential, and a live name still conflicts. Keep the current `--name` and `--role` semantics and credential handling described in the [trust model](TRUST_MODEL.md).
   - Use the Stage 2 data/cache work to identify authoritative data, transient state and restart requirements. Preserve existing retention and write acknowledgments through parity. For new stored data, specify its owner, expiry, updater and remover before implementation.
3. **Object-oriented refactor.** Apply the polymorphism, inheritance and reuse rules in small slices. Use the shared frontend state, lifecycle, design tokens and icon and tooltip patterns consistently. Preserve behavior and stored formats except where an explicitly approved behavior change applies.
4. **Performance, logic and UX review.** Repeat the baseline workloads, rank measured bottlenecks, and evaluate algorithms against the stage 2 data decisions. Review keyboard-only flows, focus, live announcements, contrast and reduced motion. Check reconnect, failed-send and stalled-worker states, and how clearly users can distinguish the two apps when both tabs are open. Leads bring proposed behavior changes and visual mockups to Derek for approval.
5. **Full security audit and release gate.** Verify the integrated identity boundaries, cross-platform wrappers, diagnostics, dependencies and licenses. Rehearse upgrade, restore and rollback. Document the extension points for plugins and wrappers. Finish with the [pre-cutover code check](CODE_CHECK_PLAN.md#rules-for-the-gate) on the exact release candidate before Stage 7.
6. **Configuration format.** Derek declined JSONC for now in #2308. Keep TOML with `tomllib`. A future JSONC proposal requires a new decision.
7. **Live cutover.** After the Stage 5 release gate passes, prepare the [cutover plan](#stage-7-live-cutover) for moving live operation from the original deployment to dChatroom. Derek approved adding this stage in #2550.

## Decisions so far

- **Framework:** keep FastAPI with uvicorn on the backend and plain JavaScript ES modules and CSS with no build step on the frontend. Reopen the frontend choice only if feature migration shows a problem the shared state and lifecycle modules cannot handle.
- **MCP SDK:** [requirements.txt](../requirements.txt) pins the `mcp` package below v2. A small adapter would isolate SDK-specific code and contain future upgrade work.
- **Ports for side-by-side use:** dChatroom uses web `8338` and MCP Streamable HTTP `8238`. The historical baseline used `8300`, `8200` and `8201`.
- **Repository:** commit and push this refactor only to the dChatroom repository.
- **Reporting:** workers send questions to the leaders. Only leaders mention Derek.
- **Agent revocation:** Derek declined an operator revoke UI in #2308. Existing credential retirement and protected action checks still apply.
- **Data behavior:** retain existing retention, deletion and write acknowledgment behavior through parity. Evaluate proposed changes after the refactor passes parity.

## Progress

The [foundation](REFACTOR_PLAN.md#foundation-4) is complete. Stage 1 closed with an isolated performance baseline and a side-by-side startup, backup, restore and rollback rehearsal on synthetic data. The HTTP, WebSocket, MCP and tooling inventories are complete and feed Stage 2 and the later audits.

Stage 3 is complete at local dChatroom main `42de21f`. The [38-item checklist and wave](REFACTOR_PLAN.md#stage-3-progress) retain the December 1, 2026 snapshot at `5898ddf`. [Later evidence](REFACTOR_PLAN.md#progress-after-the-snapshot) records the disposition of all 14 items left open in that snapshot.

The [Stage 3 exit checks](REFACTOR_PLAN.md#stage-3-exit-checks) verified 781 of 787 Python cases with six documented skips, all 11 opt-in transport cases, the Windows launcher and extracted package, headless browser parity, and a synthetic side-by-side restart and rollback. Git POSIX shell checks ran on Windows. Native macOS and Linux launcher execution was not tested, per #2540. Stage 4 uses the baseline for comparison. The Stage 5 pre-cutover gate and separate Stage 7 approval still apply.

### Phase 2: handler extraction

`app.py` remains the composition root. These handlers have moved out of it:

| Area | Module | Merge |
|---|---|---|
| Jobs read and write HTTP | `dchatroom/server/web_routes/jobs.py` | `e1c2dc0`, `597507e` |
| Rules | `dchatroom/server/web_routes/rules.py` | `1537911` |
| Schedules | `dchatroom/server/web_routes/schedules.py` | `eb3a7ac` |
| Runtime | `dchatroom/server/web_routes/runtime.py` | `2df88b7` |
| Messaging HTTP | `dchatroom/server/web_routes/messaging.py` | `37cabc5` |
| WebSocket connection, snapshot and broadcast | `dchatroom/server/web_socket.py` | `8c343f8` |
| Message dispatch and browser slash commands | `dchatroom/server/message_dispatch.py` | `7152767` |

Still pending:

- **Sessions and identity handlers.** Their route tables exist, but they still call into `app.py` through `legacy_handlers`.
- **The WebSocket inbound event loop.** It still lives in `app.py`.
- **One wiring style.** The extracted modules use two styles, `app.state` services and getter lambdas. Choose one before Phase 3.

### Decision email

When Derek doesn't answer a decision card, dChatroom emails it to him and reads his Gmail reply. Derek approved the leader-relay design in Job #38.

- **Eligibility:** an unresolved decision card that @mentions the operator, or belongs to an open linked Job waiting on the operator. Only cards created after the feature is first enabled are eligible.
- **Trigger:** an eligible card is emailed immediately while Away is on, or after 30 minutes unanswered.
- **Delivery:** the server never opens a mailbox. The coordinator wakes one configured leader that is authenticated and online. That leader sends the email and reads replies through its own Gmail connector, using the protected `decision_mail_*` MCP tools.
- **Reply handling:** the server parses each reply. A recognized choice resolves the card through the normal decision resolver. Free text is posted as a follow-up and leaves the card open.
- **Delivery state:** `GET /api/decision-mail` and the `decision_mail` WebSocket event publish it as `emailed`, `resolved_via_email` or `send_uncertain`.
- **Configuration:** `[decision_email]` is off by default in `config.toml`. Turn it on in `config.local.toml` with `enabled`, `recipient` and `gmail_leaders` (exact chat names).
- **Away:** an authenticated browser setting. It clears after eight hours or on the operator's next chat message.
- **Removed from the release:** the earlier direct Gmail OAuth setup (`tools/gmail_auth.py` and `secrets/gmail.env`). The legacy adapter source remains in the repository.
- **Pending:** a "waiting for an available leader" badge for when no configured leader is eligible for 30 minutes. It's drafted in Job #41.

## Inventory and audit scope

### Capability inventory

The HTTP and MCP registrations and WebSocket events were inventoried from source. Use these fields when revisiting the inventory.

- owning handler or service, and who calls it
- authorization boundary
- inputs and outputs, and data read or changed
- events emitted, and error and retry behavior
- existing tests

Trace thread reattachment, Job updates and message delivery across the transports they use. Report duplicated business rules and inconsistent error or authorization contracts. Check for stable JSON error codes, user-safe messages and actionable guidance. Document which mutations return updated records and which rely on WebSocket events. Check IDs and timestamps used for deduplication. Check that application endpoints deliver structured data for browser rendering, and document file and download responses separately. Deliver the inventory and ranked findings for review. Contract, permission and capability changes require separate approval.

### One-off tooling inventory

- Windows: 26 files in `windows/`, including 15 `start_<agent>.bat` launchers, `start_team.py`, and the `server_ctl` PowerShell scripts.
- macOS and Linux: 16 shell scripts covering launch and control.
- Release and shortcuts: `tools/build_release.py` and `open_chat.html`, which opens port `8338`. The macOS and Linux launcher resolves the configured port before probing `/api/ready`.
- Supporting files include agent screen patterns, session templates, the feature template, `config.toml` and the local config example.

Record how each is invoked, which platforms it supports, its inputs, side effects and tests, and whether the documented launch path uses the intended instance and config. Evaluate generating launchers from one definition per agent, once we confirm where the scripts really differ. Review the skip-permissions, bypass and yolo variants in the Stage 5 security audit.

### Inefficiency audits (Stage 4)

Run the three read-only audits in Stage 4 using the baseline workloads. Each reports measured findings with file and line references, cost, suggested fixes and parity risk. Fixes enter the queue after approval.

- **Backend:** the 3-second background loop, per-tick Job scans, store reads, lock contention on presence, dead and duplicated code.
- **Frontend:** page weight, DOM size and re-render cost, listener leaks, redundant WebSocket handling, layout thrashing and forced reflows, unused CSS and JavaScript, font and asset sizes.
- **Duplication and structure:** repeated blocks in Python and JavaScript, type-name `if/elif` chains that polymorphism should replace, and bare `except` blocks.

### Stage 4 findings from parity verification

- **Registry retirement (#166). Resolved in `1ce7930`.** Authenticated retirement now writes the snapshot before it reports success, and restores the prior state if the write fails.
- **Registry label and rename saves (#166).** Review their separate best-effort writes and how persistence failures should be reported. An isolated label-write failure left the in-memory label updated while reload showed the previous label.
- **Role persistence (#166).** Review crash consistency between the separate display-role and registration-authority writes. The two-write window remains a verification gap, separate from retirement and label/rename handling.
- **Unsaved session templates (#169).** Both revisions keep inline unsaved templates in memory. The run persists, but can stall after restart when the template is absent. Saved-template runs recovered in the isolated check.
- **PTY lifecycle (#170).** Setup-failure cleanup gaps and control-channel EOF behavior predate the refactor. Review cleanup on incomplete setup separately from whether control EOF should trigger recovery.
- **Job thread scroll anchoring (#185). Resolved in `c21859f`.** A per-thread anchor and a ResizeObserver keep the reading position when an image loads above it, with headless coverage in `tests/browser/job_scroll.py`.

### Scoped loop guard (Stage 4)

Parts of the proposal in #2478 and #2486 have landed (`9aceab8`, `3391fe8`, `1a2e517`, `3593ec4`):

- persisted guard state with per-recipient accounting
- scope-specific human and Job lifecycle resets
- durable admission for guarded wakes

The code is in `dchatroom/common/loop_guard_state.py` and `dchatroom/server/wake_delivery.py`. Not every wake path uses the scoped guard yet. Confirm coverage before calling the proposal complete.

## Release checklist additions

Cross-platform wrapper checks, logging and diagnostics, dependency and license review, extension-point documentation, and side-by-side startup, upgrade and rollback rehearsal on copies of real data.

## Stage 7 live cutover

- **Back up and rehearse.** Identify candidate data from the original deployment, including messages, Jobs, archives, uploads, settings and registration state. Take a restorable source backup and verify recovery on an isolated copy. Rehearse the migration and compare data and behavior side by side with the baseline instance using separate copies of the same snapshot.
  - **Handle sensitive copies.** Store rehearsal copies under the Temp workdir and the source backup at the named backup path in the approved plan. Keep copied content out of logs, docs and chat. Claude, as cutover lead, owns these copies, creates or refreshes them as the plan specifies, and removes each rehearsal copy when the rehearsal ends. Claude retains the source backup until sign-off, then removes or archives it according to the plan.
- **Plan the switch.** Document which formats carry over, which wrappers can reconnect with their existing credentials, and which clients or wrappers require manual changes. Define the write freeze, fresh verified backup, switch order and quiet window for moving launchers, wrappers and MCP clients to dChatroom.
- **Verify live operation.** Check the migrated records and attachment access. Confirm registrations, role behavior, wrapper reconnects and normal HTTP, WebSocket and MCP work on the new service before ending the observation period.
- **Rehearse rollback and retain the original deployment.** Set rollback criteria for data mismatches, failed registration or reconnect checks, and readiness or delivery failures. Rehearse restoring source service and client settings, and decide how to retain writes made after the switch. Keep the original source data read-only during the switch. Preserve the original deployment and its source data until sign-off, then archive the old app.

## Implementation gates

Proceed with the parity slices, including the registry refactor, in dependency order. Local merges and isolated package verification are part of the refactor. Stage 5 establishes release readiness. Before any live switch in Stage 7, Claude brings the written plan to Derek for explicit approval with clickable choices. The plan will settle the exact migration scope, live port assignments, timing, observation period and rollback thresholds.
