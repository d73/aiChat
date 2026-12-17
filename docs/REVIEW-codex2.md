# aiChat review · 17 December 2026

Reviewed through b558066 on Windows. Clean archive unittest discovery ran 1,289 tests with 16 skips and no failures. The 405 Pyright errors match the original file and message list after normalizing paths and line numbers. No type suppressions added.

## 1. Layout and architecture

- **Important · aiChat · aichat/server/app.py:1841,1938.** Five operator actions decoded IDs separately. A malformed action could terminate the stream. Fixed by routing authorized changes through one handler and keeping transport errors at the WebSocket boundary.

## 2. Repetition and reuse

- **Important · aiChat · aichat/server/rules.py:132,280,293,306,344.** Four mutation paths changed memory before save. Centralized persistence before publication so a failed write cannot leak the proposed state.

## 3. Object-oriented design

- **Pre-existing · aiChat · aichat/server/rules.py:146.** A returned dictionary could change stored status without locking or saving. List reads now copy each dictionary. Nested role lists remain shallow and should be copied before editing.

## 4. Overall quality

- **Important · aiChat · tests/test_rule_proposals.py:221,231.** The old path could turn true into ID 1 and silently delete the wrong record. Regression checks verify rejected values, socket continuity and unchanged epochs after save failure.

## 5. Risk checks

- **Important · aiChat · aichat/server/app.py:1841 and aichat/server/rules.py:132.** Reject boolean, fractional and nonpositive IDs before dispatch. Save under the store lock before publishing state and firing callbacks. Fixed. Operator authorization still precedes dispatch.

## 6. Bugs, legacy paths and coverage

- **Pre-existing · aiChat · tests/test_config_layout.py:35, tests/test_upload_continuity.py:29 and requirements.txt:1.** Temp directory case and an existing uploads directory contaminate direct checkout runs. Verify from an isolated tracked archive with a canonical temporary directory. Keep live uploads intact. Runtime ranges lack a reproducible full lock.

## 7. Prioritized hardening

- **Important · aiChat · aichat/server/rules.py:132.** Preserve the failed-save test as a merge gate. Otherwise a regression could publish unsaved operator decisions. Fixed.
- **Pre-existing · aiChat · aichat/server/app.py:1836.** Pyright reports 405 diagnostics on both the original and revised package. Narrow types module by module before enforcing a zero-error gate. Broad suppression would conceal genuine optional-value and callback errors.
