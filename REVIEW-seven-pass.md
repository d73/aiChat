# Seven-pass review following b558066

## 1. Layout and architecture
- Pre-existing · aichat/jobs/assignment.py:15 and waiting.py:90. Waiting imports assignment lazily while assignment imports the wait error. Moving the lazy import to module scope could break initialization. Extract shared exceptions before changing this boundary.

## 2. Repetition and reuse
- Important · aichat/server/rules.py:142,148,153,335. Repeated shallow copies leave the roles array shared. Use detached snapshots for returned records and callbacks.

## 3. Object design
- Important · aichat/server/rules.py:118,149,272. A callback clearing roles changed what later observers and the store saw. Reproduced and fixed with independent deep copies for each callback and public snapshot. All 33 rule tests passed.
