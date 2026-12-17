# Seven-pass review following b558066

## 1. Layout and architecture
- Pre-existing · aichat/jobs/assignment.py:15 and waiting.py:90. Waiting imports assignment lazily while assignment imports the wait error. Moving the lazy import to module scope could break initialization. Extract shared exceptions before changing this boundary.
