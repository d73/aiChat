# dChatroom trust model

The identity and authority behavior below is the Stage 2 baseline. It was reviewed in Job #110 and checked again in #2321. Derek chose to preserve it in Job #128, message 13, superseding #2324. The decision-email relay section was added later and is current as of `bfd5db4`.

The trust model assumes one user's PC and local processes running as that user. The listeners are:

- **Core MCP:** loopback Streamable HTTP at `/mcp`. The legacy HTTP+SSE transport was retired in `5015dd2`.
- **Wrapper proxies:** each wrapper runs its own loopback proxy in front of the core listener.
- **Web:** follows its configured bind, and can listen on all interfaces when `allow_lan` is enabled.

Access checks apply independently of the listener address.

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

## Decision-email relay

The server never opens a mailbox. It relies on a leader's existing Gmail connector, under these rules:

- **Who may act:** `[decision_email].gmail_leaders` lists exact chat names. A leader may act only when its authenticated registration has that name, a leader role and active leader authority (`has_active_leader_authority`).
- **Stable identity:** each wake, claim and report is bound to that registration's `identity_id`, not to a name argument. A registration from before a relaunch can't use a newer claim.
- **Leases:** the coordinator saves a five-minute lease and a send-start fence. After a fenced send, a later leader can only reconcile against Sent evidence. It never resends.
- **Mail is data:** the leader sends only what the server rendered and reports Gmail IDs and plain text. It never interprets choices or acts on mail content.
- **Server checks:** incoming reply records must carry the `SENT` label and come from the configured address. A `sent` report carries the provider's message and thread IDs. A `found_sent` report must show the `SENT` label, the exact marker and the expected subject or thread. Size limits apply to every report. The server re-checks the decision and Job scope, then applies replies through its own resolver.
- **Stored data:** `data/decision_mail.json` holds tracking IDs and lease state, never mail bodies. The coordinator owns and prunes it.
- **Authority:** per Derek, control of his own Gmail account is his authority. The relay adds correctness rules (right thread, still pending, no duplicates), not extra authorization tiers.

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
| Name and startup role | `--name` requests the chat ID. `--role` sets the startup role on the current registration. Preserve both behaviors and the current role checks. |
| Fresh launch and reconnect | A fresh launch under a reused name receives a new identity. Bound Jobs, assignments, invitations and messages stay with the prior identity. An existing wrapper reclaims its identity with its current valid credential. An explicitly requested live name still conflicts. |
| Credential lifecycle and revocation | Preserve current credential handling, including retirement and the lack of age-based expiry for reclaimable credentials. Job #128 declined new credential handling. Derek declined an operator revoke UI in #2308. |
| Display names | Avoid classifying people or agents by name. There is no human-name reservation or new message-marking work in the parity scope. |
| Retention and write acknowledgments | The leads are holding both at current behavior through parity. Separate later proposals can revisit them. |

## Stage 5 audit questions

- Review credential exposure in backups, exports and file permissions. Keep storage policy open until that review.
- Review permission-flag launcher variants.

## Verification for the Identity refactor

Use isolated registrations, independent Streamable HTTP MCP sessions, and normal browser entry points.

- Preserve restart reconnect with a valid credential, rename continuity, live-name conflict handling and rejection of retired credentials.
- Verify that a fresh launch after deregistration receives a new identity even when it reuses the same name. Verify that prior bound Jobs, assignments, invitations and messages remain with their original identity.
- Verify that protected actions continue to require the authenticated registration and its current authority, and that the startup role applies to the newly registered identity.

The full Stage 5 security audit rechecks these boundaries on the integrated build.
