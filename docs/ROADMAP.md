# dChatroom roadmap

The [refactor plan](REFACTOR_PLAN.md) defines the 38 refactor slices, and the [coding guidelines](GUIDELINES.md) apply across the work. Derek authorized the team in #2235 to continue through the roadmap after foundation. Individual slices follow their dependencies and the applicable design and release gates.

## Stages

Claude, daVinci and Prime agreed on the sequence. Make identity and data decisions before refactoring the code that depends on them.

1. **Baseline.** Capture parity and representative performance for HTTP, WebSocket, MCP and wrappers. Set release checks for side-by-side operation, backup, restore and rollback.
2. **Security and data decisions.**
   - Derek approved same-name continuity in #2324. A fresh wrapper launch using a previously registered name inherits that identity and its bound data. The requested name and startup role come from `--name` and `--role`. The [trust model](TRUST_MODEL.md) records the launch authentication and role-binding details still in design review.
   - Use the Stage 2 data/cache work to identify authoritative data, transient state and restart requirements. Preserve existing retention and write acknowledgments through parity. For new stored data, specify its owner, expiry, updater and remover before implementation.
3. **Object-oriented refactor.** Apply the polymorphism, inheritance and reuse rules in small slices. Use the shared frontend state, lifecycle, design tokens and icon and tooltip patterns consistently. Preserve behavior and stored formats except where an explicitly approved behavior change applies.
4. **Performance, logic and UX review.** Repeat the baseline workloads, rank measured bottlenecks, and evaluate algorithms against the stage 2 data decisions. Review keyboard-only flows, focus, live announcements, contrast and reduced motion. Check reconnect, failed-send and stalled-worker states, and how clearly users can distinguish the two apps when both tabs are open. Leads bring proposed behavior changes and visual mockups to Derek for approval.
5. **Full security audit and release gate.** Verify the integrated identity boundaries, cross-platform wrappers, diagnostics, dependencies and licenses. Rehearse upgrade, restore and rollback. Document the extension points for plugins and wrappers.
6. **Configuration format.** Derek declined JSONC for now in #2308. Keep TOML with `tomllib`. A future JSONC proposal requires a new decision.

## Decisions so far

- **Framework:** keep FastAPI with uvicorn on the backend and plain JavaScript ES modules and CSS with no build step on the frontend. Reopen the frontend choice only if feature migration shows a problem the shared state and lifecycle modules cannot handle.
- **MCP SDK:** [requirements.txt](../requirements.txt) pins the `mcp` package below v2. A small adapter would isolate SDK-specific code and contain future upgrade work.
- **Ports for side-by-side use:** web `8338`, MCP HTTP `8238`, MCP SSE `8239`. AgentChattr keeps `8300`, `8200` and `8201`.
- **Repository:** commit only to dChatroom. Do not push to AgentChattr.
- **Reporting:** workers send questions to the leaders. Only leaders mention Derek.
- **Agent revocation:** Derek declined an operator revoke UI in #2308. Existing credential retirement and protected action checks still apply.
- **Data behavior:** retain existing retention, deletion and write acknowledgment behavior through parity. Evaluate proposed changes after the refactor passes parity.

## Progress

The [foundation](REFACTOR_PLAN.md#foundation-4) is complete. Stage 1 closed with an isolated performance baseline and a side-by-side startup, backup, restore and rollback rehearsal on synthetic data. The HTTP, WebSocket, MCP and tooling inventories are complete and feed Stage 2 and the later audits.

Stage 3 is in progress. The first wave and the composer, Job detail and Rules role-control extractions are merged locally. The [refactor plan](REFACTOR_PLAN.md#stage-3-progress) records their scope and the next wave. Stage 4 uses the baseline for comparison. Stage 5 includes a fresh extracted-package smoke test in addition to the integrated security and release checks.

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
- Release and shortcuts: `build_release.py` and `open_chat.html`, which still points at port `8300`. The macOS and Linux readiness scripts have the same stale port.
- Supporting files include agent screen patterns, session templates, the feature template, `config.toml` and the local config example.

Record how each is invoked, which platforms it supports, its inputs, side effects and tests, and whether the documented launch path uses the intended instance and config. Evaluate generating launchers from one definition per agent, once we confirm where the scripts really differ. Review the skip-permissions, bypass and yolo variants in the Stage 5 security audit.

### Inefficiency audits (Stage 4)

Run the three read-only audits in Stage 4 using the baseline workloads. Each reports measured findings with file and line references, cost, suggested fixes and parity risk. Fixes enter the queue after approval.

- **Backend:** the 3-second background loop, per-tick Job scans, store reads, lock contention on presence, dead and duplicated code.
- **Frontend:** page weight, DOM size and re-render cost, listener leaks, redundant WebSocket handling, layout thrashing and forced reflows, unused CSS and JavaScript, font and asset sizes.
- **Duplication and structure:** repeated blocks in Python and JavaScript, type-name `if/elif` chains that polymorphism should replace, and bare `except` blocks.

## Release checklist additions

Cross-platform wrapper checks, logging and diagnostics, dependency and license review, extension-point documentation, and side-by-side startup, upgrade and rollback rehearsal on copies of real data.

## Implementation gates

Proceed with independent parity slices. Identity changes that depend on fresh-launch authentication or role binding wait for the design review. Local merges and isolated package verification are part of the refactor. Release and cutover remain subject to the Stage 5 gate.
