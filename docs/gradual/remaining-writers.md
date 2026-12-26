# G1.4 remaining writer review, Job #81

Source snapshot 2d6e27e. Line numbers below are in aiChat/aichat unless stated.
This is a migration queue. No writer has been moved or newly authorized by this list.
Compare with jobs.md and direct-access.txt after each upstream batch.

| Review batch | Entry and sink | Parity checks before sign-off |
|---|---|---|
| 1. Thread posts | server/web_routes/jobs.py:363 and server/mcp_bridge.py:377 call async and sync JobService respectively. Both converge on jobs/job_service.py:126 _repository.add_message. | Keep transport-specific actor, recipient and attachment checks. Compare persisted reply, broadcast and mention delivery, operator activity, missing target and invalid/unavailable errors. Never replay the write from both wrappers. |
| 1. Thread actions | Same web handlers at 395 set_message_pin, 406 delete_message, 416 resolve_message. | Operator and UID checks for pin, operator for delete. Preserve ID versus resolution index, pin conflict, missing and invalid responses. Accepted suggestion notifies its author when identity is present. |
| 2. Decisions | server/mcp_bridge.py:1151 set_decision_cards with peer and UID. Web jobs.py:129 and mail/coordinator.py:75 use decision_answer_guard around message operations. server/app.py:638 calls reconcile_decision_cards before maintenance. | Keep lock through pending-owner callback, no-store fallback and rejected card payload. Compare racing answers, closed cards, reconciliation retry and mail notification count using fakes. |
| 3. Metadata | Web jobs.py:263 update_title in shared PATCH and :349 reorder by status and ordered IDs. | Retain branch precedence with waiting/status edits, validation, ordering, response and change callback counts. |
| 3. Delete/archive | Web jobs.py:435 delete permanently or :439 update_status archived with cancel=True. | Keep operator 403, missing response and permanent delete reconciliation 503. Use #79 status command for cancellation without repeating a transition. Check next-ID floor. |
| 4. Restore | server/archive.py:404 create, :438 add_message, :455–459 lock and mutate _jobs then _save to restore updated_at after replies. Export reads and writes a ZIP only. | Keep restore authorization, duplicate handling, ID mapping, metadata, resolution, timestamps and partial failure report. Move private mutation behind storage boundary. Compare notifications to baseline, never dispatch live mentions. |
| 5. Rename | server/app.py:543 require_jobs().rename_channel in host channel rename. | Compare both channel names, other stores, callback order and failure propagation. Do not repeat the host operation. |
| 5. Maintenance | server/app.py:639 passes job_store to common/rotation.py:528–538. Loop variable store aliases both messages and jobs for rotate. jobs.expire_archives follows. | Keep reconciliation first, rotation lock, failure isolation and retention. Verify ZIP contents, recovery and ID continuity against synthetic files. Route only Jobs leg. |

## Adjacent owners and gaps

* #79 owns assignment service assign/accept/decline, web reassignment, ordinary status, handoff, peer close and reopen votes. Coordinate shared PATCH and cancel with that owner.
* #80 owns explicit waiting_on and wait_target changes on web and MCP.
* #82 owns watchdog tick/action/delivery, wake binding/finish, scheduled dispatch and background quota recovery. Ownership confirmed for server/run.py:342 plugin update_job_status and :454 bound resolve_restart_waits. No production caller of record_guard_review found in the Python scan.
* Bootstrap server/app.py:621–626 renames activities.json only if jobs.json is absent before JobStore construction. Require a storage helper before construction, only while enabled and with no existing destination. Store load, saves, markers and archive recovery remain storage internals.
* TermGrid/backend/migrate_chat.py:50–59 writes filtered destination jobs.json and copies next-ID data. TermGrid/tooling/managed_team_check.py:57–117 configures quota, reconciles pauses, assigns and accepts on a harness store. Only the staged new destination with both teams stopped and synthetic harness roots are approved. Stopping teams is an operational prerequisite, not enforced by the split script.
* aiChat/tools/migrate_install_layout.py copies archive members under the offline layout exception. migrate_upload_layout.py scans Job references for upload migration. jobs/wake_queue.py reads disk for fencing. The daemon uses a different jobs.json. Do not count these names alone as live Job mutations.

## Verification still required

The lexical test counts tokens. It cannot prove writer isolation. Add synthetic negatives for
aliased imports and receivers, bound callbacks, loop aliases, private mutation, same-count
substitution and scripts writing via path variables. Compare call sites by enclosing function
and operation, review dynamic dispatch manually and reconcile the inventory after #79–82.
For each batch compare success, denied, stale and retry outcomes with pre-migration
storage and effect counts. Approval of this map alone does not clear production edits.

## Writer guard at 2d6e27e

Run python -B -m unittest discover -s aiChat/tests -p test_job_writer_sites.py
alongside test_job_direct_access.py from the repository root. Compare writer-sites.txt
by path, enclosing function and normalized expression. Repeated rows count separately.
Review the old and new callers before changing any rows. This is a regression snapshot,
not permission for existing runtime bypasses. Remove migrated sites batch by batch.
No runtime exception applies to the rotation loop, restore internals or bound callbacks.

The scan follows common Python aliases conservatively across a file. It includes
some unrelated receivers, reads and copy operations for review. Computed paths,
dynamic dispatch, changes to arguments upstream of a call and aliases forwarded
between functions can escape detection. Keep the cross-language lexical check.
The offline tests inspect syntax without running migrations. They check staging,
temporary roots and the installation lock with its offline check. They cannot
establish that teams are stopped on a real machine.
