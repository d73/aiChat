# dChatroom trust model (Stage 2)

The current behavior below is the baseline reviewed in Job #110 and checked again in #2321. The approved same-name continuity behavior is a change from that baseline. Job #128 is reviewing launch authentication and role binding before implementation. The trust model assumes one user's PC and local processes running as that user. Both MCP transports listen on loopback. The web listener follows its configured bind and can listen on all interfaces when `allow_lan` is enabled. Access checks apply independently of the listener address.

## Three separate concepts

| Concept | What it is | Where it lives | What it may decide |
|---|---|---|---|
| Identity | The registry's stable `identity_id` for one registered agent | `registry.py` | Who owns bound data: assignments, invitations, bound messages |
| Authority | A role (Leader, worker, operator) checked at each action | Checked in `mcp_bridge.py` and the Jobs store | Whether an action is allowed |
| Routing context | Last-read channel or Job hint, display label | Routing hints are rebuilt after restart | Where a reply goes and how the sender is displayed |

Bound data uses the stable identity ID. In the baseline, a rename keeps the ID, a restart can reclaim it with the existing credential, and a fresh registration with a reused name receives a new ID. An explicit request for a live name retries the conflict and fails if the name stays live. The wrapper does not take a numbered name in that case.

## Current identity and authority checks

- **Agents:** the registration token, sent as `Authorization: Bearer` or `x-agent-token`. `_resolve_tool_actor` resolves it through `registry.resolve_token`. A name in a tool argument proves nothing for agent-family names, which are refused without a token.
- **Operator:** the browser session token, checked through `verify_operator`. Requests carrying agent or forwarded headers are rejected. Binding and authorization are separate. MCP binds to loopback. The tracked web config can bind on all interfaces through `allow_lan`. The current watchdog and reopen operator call sites require a direct loopback browser session, although the shared helper supports a host-interface policy for callers that supply it.
- **Wrappers:** a per-wrapper loopback proxy adds the wrapper's token and canonical name to agent calls.

## Restart, reattachment and revocation (as implemented)

- On restart, persisted registrations load as reclaimable. A wrapper that is still alive reactivates its identity by presenting its token.
- If a live instance already holds the same base and slot, the old token is retired and not revived.
- Deregister retires the token. Supersession by a fresh launch retires it too.
- A crash timeout makes the registration reclaimable. There is no age-based expiry today.
- Display attribution and operator authority are separate. Protected operator actions verify authority on their own.
- **Finding (Job #110 source review):** the compatibility label path has no separate reservation for human or operator display names. Protected operator actions independently verify the operator session.

## Product decisions and parity scope

| Topic | Decision or parity scope |
|---|---|
| Name and startup role | Use the explicit `--name` and `--role` launch arguments (#2317). |
| Same-name continuity | A fresh launch with a previously used name inherits its prior identity and all identity-bound Jobs, assignments, invitations and messages (#2324). Preserve the current conflict behavior for a live name. |
| Credential lifecycle and revocation | Keep the existing lack of age-based expiry for reclaimable credentials during parity. Derek declined an operator revoke UI in #2308. Existing retirement behavior remains the baseline. |
| Display names | Avoid classifying people or agents by name. There is no human-name reservation or new message-marking work in the parity scope. |
| Retention and write acknowledgments | The leads are holding both at current behavior through parity. Separate later proposals can revisit them. |

## Design review and audit questions

- The decisions in #2317 and #2324 apply to launches using the specified name and role. Job #128 is reviewing whether same-name continuity or a Leader role should require launcher authentication and how to bind the identity and role to the new registration. The launch authorization mechanism is open. Protected actions continue to check the authenticated registration and its current authority.
- Review persistence of the name-to-identity association across deregistration and restart. The proposal makes the registry the owner and registration the updater. It proposes no automatic expiry and manual removal by the operator. Confirm removal and failure handling in the design review before introducing any stored data.
- Review credential exposure in backups, exports and file permissions. Keep storage policy open until that review.
- Review permission-flag launcher variants in the full Stage 5 security audit.

## Verification for the Identity refactor

Use isolated registrations, both MCP transports (streamable HTTP and SSE), and normal browser entry points.

- Preserve restart reconnect with a valid credential, rename continuity, live-name conflict handling and rejection of retired credentials.
- Record the fresh same-name launch as an intended parity difference. Verify identity and bound-data inheritance after deregistration and after restart.
- Verify that a failed replacement registration leaves the old credential and role authoritative. Verify that delayed cleanup from the replaced registration cannot change the new registration.
- Verify that protected actions continue to require the authenticated registration and the appropriate current role. Add coverage for the launch authentication and role-binding contract once reviewed.

The full Stage 5 security audit rechecks these boundaries on the integrated build.
