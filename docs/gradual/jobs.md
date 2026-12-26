# G0.1 Jobs caller review

Base 57037f9, including #68. Paths below are relative to aiChat/aichat unless qualified.
Read alongside direct-access.txt (repository path, matched spelling, occurrence count).
Test names are anchors under aiChat/tests, not claims of execution. A dash means no
separate persistent write or scheduled effect identified on that leg.

| Caller and authority | Check and storage | Result, broadcast or delayed effect | Recovery and existing coverage / gap |
|---|---|---|---|
| static/jobs.js sidebar and jobs/attention.js, browser user | Filter projected Jobs, select by ID, reorder via web handlers | List and attention state, opens detail, order saved by server | Refresh from jobs frame. test_job_filter_pref, gap for reconnect during reorder |
| static/jobs/detail.js panel and static/composer/index.js, browser user | #68 shares input, menus and uploads. main-job checks Jobs.canSend then sendJobMessage. Server validates reply target and attachments | Thread post via service, message persisted, change notification and possible mention wake | Reload thread before retry. browser/main_job and job_scroll. Check draft, pending upload and reply target across channel switches |
| static/timeline.js and chat/message-actions.js, browser user | Linked Job identity and channel, navigation reads only | Main panel opens, composer switches with it. In static/chat/panels.js, revealLinkedJobPanel preserves scroll and yields to an explicit panel choice. Startup restoreSidePanel skips Jobs even if remembered | Refresh missing target. browser/chat_timeline, gap for deleted links |
| static/chat/inbox.js and chat/decisions.js, browser user | web_routes/messaging merges unanswered candidates with service list. Resolve by Job and message, reopen choice binds metadata | Resolution or decision changes thread, refresh Inbox and timeline | Requery stale cards. test_inbox, test_job_decision_cards, browser/termgrid_inbox. Check simultaneous mail answer |
| G1.1 web user, server/web_routes/jobs.py lines 448–462 | JobService.list_jobs forwards channel and status to repository.list_all with empty filters mapped to None. get_job and get_messages call repository.get and get_messages by ID | List, Job or message array. Only None triggers missing_job with fallback "Job not found" for detail or "not found" for messages | No write or broadcast. test_job_read_projections. Preserve empty message arrays |
| G1.1 MCP chat_read, server/mcp_bridge.py lines 566–572 | Direct jobs.get(job_id) bypasses JobService. Missing Job returns Error with _missing_job_message before destination changes | Copies messages and returns header and thread. When sender is supplied, reads.read_job(sender, job_id) sets the default destination for later chat_send | No Job write. Check sender isolation and destination after a failed read separately from scoped sends |
| server/web_routes/jobs.py, web user | Configured store, operator checks vary by action. Status/title/assignee/wait, delete, reorder and pins use store directly. Web line 242 and MCP mcp_bridge.py line 1225 both pass can_read=lambda job: True for wait targets | Updated object or errors, on_change feeds clients. Handoff can dispatch invitations | Refresh conflict before resubmit. test_job_reassign_web, test_job_wait_targets, test_job_message_pin. Audit route permissions separately |
| Same routes, decision and reopen | decision_answer_guard, expected UID and lifecycle checks on reopen | Resolve message or request/decide reopening, update status and cards | Conflict or reconciliation pending, reload. test_job_reopen, test_job_decision_cards |
| server/web_socket.py, connected client | Snapshot via list_all, no mutation | jobs frame, server/app wires on_change | Reconnect for fresh list. test_job_read_projections, gap for missed notifications |
| server/mcp_bridge.py, registered peer | Scoped post checks UID/channel when supplied and recipient identity. jobs/job_service validates reply and assignment | Repository add_message, assign/accept/decline. Tool result or error, invitations and mention delivery | Recheck assignment ID and pending deliveries. test_job_assignment_mcp and integration |
| MCP peer lifecycle tools | close_as_peer checks version and actor. Waiting, decision cards, quota and handoff policy use direct methods | Store changes, tool response, possible invitation | Re-read header on conflict. test_job_close_mcp, test_job_wait_targets. Check quota retry |
| server/agents, mention_receipts, mention_recovery, wrappers/wrapper and wrapper_api | Pending assignments and receipt lookup. jobs/wake_queue reads jobs.json outside store and checks identity, version and fencing depending on trigger | Spool, take_trigger and managed dispatch can wake a process | Revalidate queued entry after restart. test_job_assignment_integration. Gap between dequeue and acknowledgement |
| jobs/job_watchdog automatic tick | Inspect list and pending wake UIDs, tick_watchdog then deliver_watchdog_wake | Timer changes state, sends eligible wake and tracks receipt | Reconcile pending UID, preserve snooze. test_job_watchdog |
| Web watchdog operator | Route delegates watchdog_action, conflict checks | Action response, persisted snooze or other watchdog state affects next tick | Reload on conflict. test_job_watchdog, gap for race with tick |
| mail/coordinator, replies and request_cleanup, relay and inbound respondent | Look up thread and closed decision, decision_answer_guard before answer | Mail request state, external send and reply processing, cleanup | Recheck closure before late reply. test_decision_mail_replies and test_decision_mail_cleanup. Check send before receipt crash |
| server/context, app, run and quota_policy, trusted host | Configure store, legacy activities migration, rotation check, quota grace, channel rename, restart waits and wake leases | Startup reconciliation, bind/finish queued wakes, app notifications | Reconcile cards, pauses and restart waits. test_job_persistence. Gap for partial startup |
| jobs/jobs and repository plus assignment, waiting, pins and guard | Lock and domain checks, active records and next-ID marker | Save jobs.json and notify observers, retain allocation floor | Load records and reconcile. test_job_store, test_job_store_golden, test_job_guard_history |
| common/rotation, jobs/job_archive and retention, maintenance | Jobs ZIP member and retention selection | Rotate history and expire archives, no client response | Check pending rotation before startup. Verify interrupted expiry separately |
| server/archive via web_routes/messaging, export user and restore operator | Export list to ZIP. Validate array and restore permission. Import uses create/add_message and private _lock, _jobs, _save | Download or import result with warnings, durable changes | Malformed member can be skipped. Check partial replay and duplicate IDs before retry |
| aiChat/tools/migrate_install_layout and migrate_upload_layout, local operator | Filename and layout selection, ZIP member or active JSON references | Filesystem migration, no server broadcast | Compare source and destination before rerun. Gap for interrupted migration |
| TermGrid/backend/migrate_chat and tooling/managed_team_check, local tooling | Filter source Jobs, copy next-ID marker, inspect output. Check harness constructs store under test root | Destination JSON or harness result, no web response | Verify copied records and ID floor. Gap for mixed legacy layouts |

## Guard and limits

Run from DTU root with Git metadata using
`python -B -m unittest discover -s aiChat/tests -p test_job_direct_access.py`.
Inspect every changed count against the caller rows before editing the baseline.
Remove entries as callers migrate. No blanket exemptions for existing callers.

The scanner includes tracked and nonignored untracked source files outside tests.
It counts lexical evidence, including imports, comments, packaging names, session
store matches and the unrelated daemon jobs.json configuration. These are review
noise, not additional aiChat writers. Python receiver names are heuristic.
Dynamic paths, aliases, same-count substitutions and runtime authorization require
manual review. Browser projections are covered by the matrix, not inferred from
array accesses. Disabled mode, replay after re-enable and cross-transport parity
remain future gates. No live delivery or browser flows were exercised here.

## G1.1 list and detail reads

The preceding matrix describes the G0 baseline. Application.configure creates
one JobGateway extending JobReadGateway around the existing JobService. HTTP list/detail, inbox and
the active Jobs callback use app.state.job_gateway. The application passes the
same object into WS initialization and run.py binds it to MCP at startup.
A standalone MCP bridge with only a store retains its legacy direct lookup.
Errors propagate once. Sender resolution, destination updates, missing-record
responses and message reads remain in the original handlers.

The synthetic transport test replaces only the isolated gateway's reader.
It checks all five consumers, then accepts an assignment and records delivery.
After restoration, HTTP and MCP see the new state without replay or migration.
There is no runtime selector or new write path.

Remaining direct reads include MCP post validation, app event and rename
handling, mention receipts, archive export, run.py callbacks, mail coordination,
watchdog and external tooling. See direct-access.txt for the lexical inventory,
which also includes types and unrelated matches. G1.1 introduced no
live selector, write routing, wake producer or storage layer.

From aiChat with the project interpreter and a disposable temporary directory,
run `python -B -m unittest discover -s tests -p "test_job*.py"` for contracts.
Run python -B -c "import sys,runpy; sys.path.insert(0,'tests'); runpy.run_module('test_job_gateway',run_name='__main__')"
for median microseconds per call across seven batches of 50 on the synthetic
fixture. Direct calls use the same repository as the adapter. These figures
reuse the app-scoped gateway and exclude startup, network and rendering time.

## G1.2 waiting commands

Application.configure constructs JobGateway(reader, store) in aichat/jobs/gateway.py.
The reader is the existing JobService. The store is the same JobStore used by
legacy handlers. run.py shares app.state.job_gateway with the MCP bridge.
An isolated bridge with only a store uses LegacyWaitCommands for compatibility.

| Gateway method | Command inputs | Existing behavior |
| --- | --- | --- |
| set_waiting_on | SetWaitingOn(job_id, waiting_on, actor, quota_episode, expected_version) | Normalize or clear a recipient. Only delegated quota changes check and advance the lifecycle version. |
| set_wait_target | SetWaitTarget(job_id, wait_target, actor, can_read) | Set a Job dependency or restart wait. Preserve the caller's visibility check and store projections. |

BrowserActor carries the verified operator flag. HTTP still rejects a mixed
wait_target request and requires an operator for that target. Plain person
updates retain the previous permission rules, including the store check when
replacing a typed wait. PeerActor carries the authenticated registration and
active peer flag. The store checks assignee, assigner, recipient and delegation
eligibility under its existing locks. Transport handlers translate errors.

JobStore alone saves and notifies. The gateway never broadcasts or retries.
test_job_wait_gateway exercises the application callback and records outgoing
frames. It checks one save and update per change, none on denial, stale quota
version or unchanged retry. The stale quota test substitutes eligibility only.
Reply-driven clearing, resolution on close or restart, wake processing and all
other writers remain outside these two commands.

## G1.3 assignment and lifecycle

HTTP uses request.app.state.job_gateway. MCP uses the same object when configured.
The standalone MCP adapter requires a store and an enabled room. AssignmentService
retains actor checks and resolves implicit channels through the gateway. Assignment,
acceptance, decline, reassignment, ordinary status, handoff policy, manual quota
actions, peer close and browser reopen requests and votes commit through JobStore.
The service owns no retry or broadcast. Invitation dispatch still runs after a
successful return and reads pending deliveries through the configured gateway.
The browser creates the existing once-only reopen card after the request succeeds.

The operator archive branch belongs to G1.4. The plugin status callback and
background quota recovery are separate. Both status callers can use
job_gateway.update_status with the existing expected_status, expected_scope
and cancel keywords. Guard the call when the room disables Jobs.

test_job_lifecycle_parity runs the same rejection and close race against both
boundaries. test_job_assignment_mcp checks invitation delivery and restart retry.
test_job_reopen and test_job_reassign_web cover browser authority and response codes.

## G1.4 · Remaining writes

The configured room owns a single JobGateway. Browser and MCP handlers validate
their callers and translate errors. JobStore remains the only live record writer.
The gateway reuses the existing store lock, callbacks and receipt handling.

- Thread posts use JobService for delivery. Pins, resolution, deletion, ordering,
  title changes and operator archive requests use the same gateway as lifecycle actions.
- General decisions remain in chat. Linked decisions take the existing Job guard.
  The mail relay stays independent of the browser and skips Job work while disabled.
- Watchdog ticks, operator actions, restart waits, quota reconciliation, plugin status
  requests and wake receipts share the room gateway. General schedules still run.
- Restore is admitted before importing any records. Only the local operator can
  restore Jobs. Timestamp repair lives inside storage. Rename, rotation and retention
  use the gateway. Startup recovery before service construction uses the legacy
  writer adapter, as does isolated restore with a bare store.

See remaining-writers.md for the original call sites and named offline exceptions.
The current inventories include reads, adapter calls and unrelated lexical matches.
Review the caller and receiver of each change. A passing snapshot alone cannot
rule out dynamic access.

## G1.5 · Optional Jobs in an isolated room

Jobs defaults to enabled. With the test room stopped, set the top-level
`jobs_enabled` field in its `config/settings.json` to the JSON boolean `false`.
Start the room again. To restore Jobs, stop the room, remove the field or set
it to `true`, and start it again. Keep the data directory intact.
This setting is for startup. It is not a browser toggle.

While disabled, the room does not open the Job store or migrate legacy records.
Job routes reject requests, the WebSocket omits the Jobs snapshot, and agent
commands cannot redirect a Job reply to a channel. Ordinary chat, authenticated
agent replies, Inbox and general decisions continue. A mixed archive containing
Jobs is rejected in full. Export and import of plain chat remain available.

Job links show an unavailable notice. An open browser keeps an unsent Job draft
and its attachments separate from the channel draft. Returning to the channel
does not send the reply. Draft retention here covers a connected page or its
reconnection, not clearing browser state. On restore, queued work still goes
through identity, quota and receipt checks.

### Verification

Use synthetic data and a disposable scratch directory. Run the two inventory
tests and the Jobs, archive, quota, schedule, wake and decision suites. The
opt-in HTTP and WebSocket tests under tests/parity use AICHAT_PARITY_TEMP.
test_jobs_room_restart.py starts the real server in a temporary room three
times and checks the enabled, disabled and restored states. Run the headless
jobs_switch.py, main_job.py and job_navigation.py checks under tests/browser
for drafts, uploads, links, recipient selection, focus and keyboard navigation.

This milestone isolates Jobs inside aiChat. An independently installed workflow,
a replaceable renderer and durable effect migration are later phases.

## G2 · Inspector query contract

Agents can use job_discover(channel=None, status=None) and job_inspect(job_id, cursor=None) with their active peer session. Discovery returns only summaries.

Use the existing Jobs list to find a visible Job by channel and status.
For example, request `GET /api/jobs?channel=dtu`, then use the selected
number in `GET /api/jobs/124/inspect`. The session determines the viewer.
A list entry or a previously displayed action never grants permission.

Example first page for a reader who cannot see the linked Job

```json
{
  "summary": {"id": 124, "channel": "dtu", "title": "Verify package", "status": "core.active"},
  "assignment": {"assignee": "Morgan", "assigned_by": "Riley", "state": "accepted"},
  "wait": {"kind": "unavailable"},
  "actions": [],
  "history": [
    {"label": "Accepted assignment", "actor": "Morgan", "time": 1798000000}
  ],
  "next_cursor": null
}
```

Read history newest first, up to 25 recorded events per page. Times use
Unix seconds when known. An empty page does not imply that nothing happened.
For an older page, URL-encode the opaque next_cursor as the cursor query
parameter. Stop at null. Discard the snapshot on viewer or Job changes.

| HTTP result | Client behavior |
| --- | --- |
| 403 Jobs disabled | Clear the inspector and return to disabled mode. |
| 404 unavailable | Clear details for both missing and unreadable Jobs. |
| 409 invalid or stale cursor | Discard old pages and offer a fresh read. |

Inspection must leave read positions, assignments, reminders and delivery
queues unchanged. Return to the thread to perform an action. Refreshing
the inspector must preserve unsent reply text and attachments.
