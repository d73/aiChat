# dChatroom roadmap

The [refactor plan](REFACTOR_PLAN.md) defines the 38-Job queue, and the [coding guidelines](GUIDELINES.md) apply across the work. The foundation was authorized separately. The remaining work in this roadmap requires Derek’s approval before it starts.

## Stages

Claude, daVinci and Prime agreed on the sequence. Make identity and data decisions before refactoring the code that depends on them.

1. **Baseline.** Capture parity and representative performance for HTTP, WebSocket, MCP and wrappers. Set release checks for side-by-side operation, backup, restore and rollback.
2. **Security and data decisions.**
   - Which current checks establish identity and authority when an agent reattaches to a thread, and how do those checks behave after restart or revocation? Verify the current behavior and agree on the [draft trust model](TRUST_MODEL.md) before the Identity refactor.
   - Decide what is authoritative, what may be cached or expire, and what must survive restart before changing Jobs and Messaging storage. For new stored data, specify its owner, expiry, updater and remover.
3. **Object-oriented refactor.** Apply the polymorphism, inheritance and reuse rules in small slices. Use the shared frontend state, lifecycle, design tokens and icon and tooltip patterns consistently. Preserve behavior and stored formats.
4. **Performance, logic and UX review.** Repeat the baseline workloads, rank measured bottlenecks, and evaluate algorithms against the stage 2 data decisions. Review keyboard-only flows, focus, live announcements, contrast and reduced motion. Check reconnect, failed-send and stalled-worker states, and how clearly users can distinguish the two apps when both tabs are open. Leads bring proposed behavior changes and visual mockups to Derek for approval.
5. **Full security audit and release gate.** Verify the integrated identity boundaries, cross-platform wrappers, diagnostics, dependencies and licenses. Rehearse upgrade, restore and rollback. Document the extension points for plugins and wrappers.
6. **JSONC config decision after cutover.** The decision is deferred. The app currently reads TOML with `tomllib`. Weigh the editing benefit against the parser, migration and compatibility costs. A proposed migration could read both formats for one release and retain the TOML file for rollback.

## Decisions so far

- **Framework:** keep FastAPI with uvicorn on the backend and plain JavaScript ES modules and CSS with no build step on the frontend. Reopen the frontend choice only if feature migration shows a problem the shared state and lifecycle modules cannot handle.
- **MCP SDK:** [requirements.txt](../requirements.txt) pins the `mcp` package below v2. A small adapter would isolate SDK-specific code and contain future upgrade work.
- **Ports for side-by-side use:** web `8338`, MCP HTTP `8238`, MCP SSE `8239`. AgentChattr keeps `8300`, `8200` and `8201`.
- **Repository:** commit only to dChatroom. Do not push to AgentChattr.
- **Reporting:** workers send questions to the leaders. Only leaders mention Derek.

## Planned reviews pending approval

### Capability inventory (read only, before the Identity and Jobs slices)

Enumerate HTTP and MCP registrations and WebSocket events from the code. For each capability, record the following.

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

Record how each is invoked, which platforms it supports, its inputs, side effects and tests, and whether the documented launch path uses the intended instance and config. Evaluate generating launchers from one definition per agent, once we confirm where the scripts really differ. The skip-permissions, bypass and yolo variants get a security look in stage 2.

### Inefficiency audits (on hold)

The three read-only audits are on hold. Each reports measured findings with file and line references, cost, suggested fixes and parity risk. Fixes enter the queue only after approval.

- **Backend:** the 3-second background loop, per-tick Job scans, store reads, lock contention on presence, dead and duplicated code.
- **Frontend:** page weight, DOM size and re-render cost, listener leaks, redundant WebSocket handling, layout thrashing and forced reflows, unused CSS and JavaScript, font and asset sizes.
- **Duplication and structure:** repeated blocks in Python and JavaScript, type-name `if/elif` chains that polymorphism should replace, and bare `except` blocks.

## Release checklist additions

Cross-platform wrapper checks, logging and diagnostics, dependency and license review, extension-point documentation, and side-by-side startup, upgrade and rollback rehearsal on copies of real data.

## What is authorized

The existing authorization covers the [foundation work](REFACTOR_PLAN.md#foundation-4) and recording this roadmap. The foundation provides parity fixtures, isolated ports and router boundaries, and shared frontend primitives. The remaining baseline measurements, inventories, audits, refactor slices and release work require approval. The post-cutover JSONC decision is deferred.
