# Pre-cutover code check plan

Derek asked in #2554 for a code check before the live cutover. It confirms that the refactor followed the agreed [guidelines](GUIDELINES.md), that every test passes, and that nothing else was missed. The gate is the final part of the [Stage 5](ROADMAP.md#stages) release gate, run on the exact release candidate before [Stage 7](ROADMAP.md#stage-7-live-cutover). Stage 7 does not start until it passes.

## Rules for the gate

- **Exact candidate.** Run every check on one release candidate: the extracted release archive and the source revision it was built from. Record the revision and the commands used.
- **Read-only audits.** Workers run the audits on disjoint areas and report findings. Fixes are separate Jobs. After a fix, rerun the gate that failed.
- **Cite the rule.** Every finding names the guideline line it breaks. Where the guidelines are silent, list the point as a proposed new rule for Derek, not a failure.
- **Record exceptions.** An approved at-parity structure that breaks a guideline is neither failed nor passed silently. Record it as an exception with its reason and bring it to Derek before cutover.
- **Report skips.** Every skipped test is listed with its reason. Native macOS and Linux runs are recorded as not tested, per Derek in #2540.
- **Reviewers.** Prime consolidates traceability and test evidence. Claude reviews identity, persistence and error handling. daVinci reviews frontend and accessibility.

## Checks

### 1. OOP conformance

Trace each of the 38 refactor items in [REFACTOR_PLAN.md](REFACTOR_PLAN.md) to the guideline it follows and the code or test that shows it. Do not use class count as a measure. Check:

- **Layers and ownership.** Handlers only authenticate, validate and translate. Services own workflow rules. Storage adapters own persistent reads and writes. Dependencies are built at startup and passed in, with no mutable module globals. The dependency-direction test covers every new module. (Guidelines, Boundaries and state, lines 7–8.)
- **Dispatch.** No type-based `if/elif` or `switch` chain remains where a common contract applies. (Object-oriented coding practices, bullet 1.)
- **Inheritance.** Hierarchies are a base and its direct subclasses. A third level is explained. Subclasses are drop-in substitutes, and no required hook ends in a `NotImplementedError` trap. (Bullet 2, line 18.)
- **Composition and injection.** Collaborators arrive through constructors. Each class has one responsibility and a narrow public API. (Bullet 3.)
- **Reuse.** No second copy of shared behavior. Value-only variants are configuration or data. (Bullet 4.)
- **Value objects and UI controllers.** Domain data uses frozen dataclasses or similar. Stateful UI controllers pair `mount()` with `destroy()`. (Bullet 5, line 21.)
- **Extension points.** Wrappers, plugins, session templates and Job lifecycle each have a small interface and one registration point. (Extension points.)
- **Cohesion.** Flag modules over about 300 lines and functions over about 40 for review, starting with `app.py`, `mcp_bridge.py`, `registry.py`, `chat.js` and `style.css`. The guideline asks for judgment, so these are review prompts, not failures. (Verification and review, last bullet, line 44.)
- **Dead code.** No unused files, functions or leftover inline logic that the plan said to extract.

### 2. Tests

- Run the full Python suite, the Node tests, the release tests, and the HTTP, WebSocket and MCP parity suites. Use the extracted release archive and the source tree.
- Run the whole suite three times to catch flaky tests.
- List every skip with its reason, such as the Windows symlink cases.
- Run `ruff` and `node --check`, and compare lint results against the baseline.
- Report coverage gaps on the refactored modules.

### 3. Parity against the upstream baseline

Run the full parity harness against the upstream baseline identified in the refactor plan. Every difference must match an approved behavior change or go into the report. (Compatibility and upgrades.)

### 4. Error handling and resources

- Find exceptions that can end a background thread. Re-check rotation with failure injection: since `913324a` the runtime logs a maintenance failure, retries, and keeps room checks running. Each background failure logs the operation and identifiers, never credentials or message content, and has a recovery path. (Errors and background work.)
- Check retried Job operations and wake deliveries for duplicate effects.
- Repeat the baseline workloads and compare memory, handles and process counts, to find unbounded growth and leaks.

### 5. Data compatibility

A synthetic check that dChatroom loads the baseline checkout's on-disk formats and that its own output loads back. Each new or changed stored format has a version, a migration path, and a named owner, expiry, updater and remover. This is the quick pass before the real-data rehearsal in Stage 7.

### 6. Release hygiene

- The manifest and allowlist are complete, and the package loads from an extracted archive.
- Dependency pins and licenses are reviewed.
- Configuration defaults match the documented ones.
- Keep the baseline instance's ports, credentials and paths out of hardcoded defaults. Keep secrets out of logs.
- No leftover scratch files or worktrees.

### 7. Identity and persistence review (Claude)

Review the integrated identity, registration, authorization, deletion and persistence boundaries against the [trust model](TRUST_MODEL.md). Confirm that the decisions Derek made hold: no operator revoke control, no credential expiry, current registration and reconnect behavior, and retention and write acknowledgments at parity. Include the decision-email relay: claims bound to the authenticated leader registration, the send fence, no resend after an uncertain result, mail content treated as data, and `decision_mail.json` holding no mail bodies.

### 8. Frontend and accessibility (daVinci)

- Zero console errors and unhandled rejections on cold load and reconnect.
- Keyboard flow, visible focus, labels, SVG icon tooltips and live announcements.
- Day and Night themes and narrow widths.
- No unsafe `innerHTML` on untrusted text.
- Stylesheet and script load order verified from the extracted archive.

### 9. Docs match code

The roadmap, refactor plan, trust model and guidelines are accurate against the code. TODO and FIXME items are triaged.

## Report and decision

Prime consolidates one report: each check, its result, the revision, the commands, failures, skips and exceptions. Findings are ranked, with the ones that block cutover marked. Claude brings Derek a summary with clickable choices for each exception and each proposed new rule. Stage 7 starts only after the gate passes and Derek approves.
