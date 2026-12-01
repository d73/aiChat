# dChatroom trust model (Stage 2 draft)

This Stage 2 draft describes current behavior at `3da412f`. All proposed changes are pending Derek's approval. The trust model assumes a single user's PC and local processes running as that user. Both MCP transports listen on loopback. The web listener follows its configured bind and can listen on all interfaces when `allow_lan` is enabled. Access checks apply independently of the listener address.

## Three separate concepts

| Concept | What it is | Where it lives | What it may decide |
|---|---|---|---|
| Identity | The registry's stable `identity_id` for one registered agent | `registry.py` | Who owns bound data: assignments, invitations, bound messages |
| Authority | A role (Leader, worker, operator) checked at each action | Checked in `mcp_bridge.py` and the Jobs store | Whether an action is allowed |
| Routing context | Display name, last-read channel or Job hint, label | In memory, rebuilt after restart | Where a reply goes. Never who someone is or what they may do |

Bound data keys on identity, never on a name. Renaming keeps the identity. Reusing a name gets a new identity and inherits nothing.

## Proof of identity

- **Agents:** the registration token, sent as `Authorization: Bearer` or `x-agent-token`. `_resolve_tool_actor` resolves it through `registry.resolve_token`. A name in a tool argument proves nothing for agent-family names, which are refused without a token.
- **Operator:** the browser session token, checked through `verify_operator`. Requests carrying agent or forwarded headers are rejected. Binding and authorization are separate. MCP binds to loopback. The tracked web config can bind on all interfaces through `allow_lan`. The current watchdog and reopen operator call sites require a direct loopback browser session, although the shared helper supports a host-interface policy for callers that supply it.
- **Wrappers:** a per-wrapper loopback proxy adds the wrapper's token and canonical name to agent calls.

## Restart, reattachment and revocation (as implemented)

- On restart, persisted registrations load as reclaimable. A wrapper that is still alive reactivates its identity by presenting its token.
- If a live instance already holds the same base and slot, the old token is retired and not revived.
- Deregister retires the token. Supersession by a fresh launch retires it too.
- A crash timeout makes the registration reclaimable. There is no age-based expiry today.
- Display attribution and operator authority are separate. Protected operator actions verify authority on their own.
- **Finding (Job #110 source review):** the compatibility label path has no separate reservation for human or operator display names. A label can look like an operator without holding operator authority. The label policy is a decision for Derek.

## Points to verify, not yet findings

1. What starts and refreshes an expiry clock for reclaimable credentials. Current heartbeats refresh live presence in memory and do not persist a clock, so an expiry would need a persisted timestamp.
2. How credentials are exposed through backups, exports and file permissions. Same-user file access explains part of the risk, but a storage policy waits for this review.
3. Which checks Derek considers show-only. He has not said which, and we will not label a check superficial without that.

## Parity checks for the refactor

Verify on isolated registrations, through both MCP transports (streamable HTTP and SSE) and through the normal browser entry points:

- a legitimate reconnect after restart reattaches the same identity
- a rename keeps the identity and its bound data
- revocation prevents reattachment
- name reuse gets a new identity with no inherited bound data
- bound assignments, invitations and messages stay with the original identity

## Decisions for Derek (nothing changes until approved)

| # | Decision | Proposal |
|---|---|---|
| a | Credential expiry | Consider an expiry period for reclaimable credentials. The clock's start and refresh rules remain open. The registry would own the expiry record, and deregistration, supersession or an expiry sweep would remove it. |
| b | Human and operator names | Decide whether to reserve human and operator display names for the operator session. |
| c | Operator revoke control | Consider an audited, operator-only "revoke agent" action in the browser. Any revoke UI requires a mockup and Derek's approval before implementation. |
| d | Compatibility labels | Decide how clearly compatibility labels are distinguished from, or kept apart from, human and operator names, and where they may appear. |
| e | Token storage | Open question. No storage policy is proposed until the backup, export and file-permission review is done. |
| f | Permission-flag launchers | Review the skip-permissions, bypass and yolo launcher variants in the full security audit. |

## Not proposed

No code, permission or data-format change. The full security audit in Stage 5 re-checks this model on the integrated build.
