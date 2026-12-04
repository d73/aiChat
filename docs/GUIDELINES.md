# dChatroom refactor guidelines

Follow the [web-app-template local-backend profile](https://github.com/d73/web-app-template/blob/main/TEMPLATE.md). When these guidelines conflict with the template, the template takes precedence unless Derek approves an exception, recorded at the [pre-cutover code check](CODE_CHECK_PLAN.md#rules-for-the-gate). These practices apply as code is refactored. Each refactor still needs its own approved scope.

## Boundaries and state

- HTTP, WebSocket, and MCP handlers authenticate, validate, and translate requests and events. Application services own workflow rules. Storage adapters own persistent reads and writes. Runtime adapters expose presence, registration, and the wrapper wake spool through explicit interfaces.
- Build dependencies at startup and pass them to their callers. Keep mutable state out of module globals. Services depend on interfaces and stay independent of transport, storage, and runtime implementations. Add a focused dependency-direction test when extracting these boundaries.

## Extension points

- Give each existing family of variants that needs extension, such as wrappers or plugins, a small interface and one registration point. A variant should need changes only to its own implementation and registration. Use configuration when only the values vary.
- Extract session-template and Job lifecycle interfaces around existing callers and use cases. Introduce an abstraction when it makes a supported extension easier to implement or test.

## Object-oriented coding practices

- Dispatch behavior through a common contract, such as a Python `Protocol` or a base class. Replace type-based `if/elif` and `switch` chains with implementations of that contract so callers can use new variants without changing their dispatch logic.
- Use inheritance for genuine shared lifecycle or template-method behavior. Keep hierarchies to a base and its direct subclasses. Explain any third level in the PR. Every subclass must be a drop-in substitute that preserves the base contract and invariants. Required hooks belong in the abstract contract so a usable subclass never reaches a `NotImplementedError` trap.
- Compose independent capabilities such as locking, retries, wake delivery, and accessibility helpers. Inject collaborators through constructors and give each class one responsibility and a narrow public API.
- Search for reusable code before writing a new implementation. When a PR introduces the second copy of shared behavior, extract one implementation in that PR and add one test for it. Express value-only variants as configuration or data.
- Use frozen dataclasses or other immutable value objects for domain data. Keep workflow and state changes behind explicit service or controller methods. Give stateful UI controllers explicit `mount()` and `destroy()` methods that pair listener and subscription setup with teardown. Keep pure stateless helpers as plain functions.

## Compatibility and upgrades

- Use the upstream project cited in the README as the behavior baseline. Capture HTTP status codes and bodies, WebSocket event shapes and ordering, MCP inputs and results, wrapper registrations and wakes, and the behavior of saved data across restarts.
- Keep on-disk formats compatible during parity work. For new or changed stored data, record its owner, expiry, updater, and remover in the spec. Give new formats a version and define a migration path for format changes.
- Rehearse upgrades and rollback on isolated copies. Exercise interrupted migrations, retries, and restarts. Run dChatroom and the upstream project on separate ports with separate data directories and registrations during side-by-side verification.

## Errors and background work

- Preserve public error contracts during behavior-preserving changes. Log background failures with the operation and relevant identifiers, keeping credentials and message content out of logs. Give each failure an explicit recovery path and keep unrelated checks running.
- Ensure retried Job operations and wake deliveries preserve consistent state and avoid duplicate effects. Inject clocks, presence sources, and other external inputs where they control behavior so tests can reproduce timing and failure cases.

## Frontend

- Use plain ES modules organized by feature. Keep transport and client state shared across features that use the same data. Reconcile WebSocket reconnects, ordering, and deduplication in the client state layer. Render from that state.
- Render untrusted text with text nodes or `textContent`. Route supported rich content through the shared, sanitized renderer. Use the template’s design tokens and shared UI patterns.
- Preserve theme and responsive behavior, visible focus, keyboard flows, accessible labels, SVG icon tooltips, and live announcements where they help users follow changes. Verify applicable behaviors in headless browser checks. Use daVinci’s review and obtain mockup approval for visual changes.

## Verification and review

- Keep each PR focused on a reviewable behavior boundary. Capture existing behavior before moving it and verify through the normal entry points. Call out intentional behavior changes and report which checks passed and which remain unverified.
- Run integration checks with isolated data, spare ports, headless browsers, and hidden child processes. Keep scratch files and worktrees under `C:\Users\DL\Documents\Github\Temp` and remove them when finished.
- Review cohesion around 300 lines per module or 40 per function. Use judgment for declarative code and split when the resulting pieces have clearer responsibilities.
