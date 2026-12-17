# Seven-pass review following b558066

## 1. Layout and architecture
- Pre-existing · aichat/jobs/assignment.py:15 and waiting.py:90. Waiting imports assignment lazily while assignment imports the wait error. Moving the lazy import to module scope could break initialization. Extract shared exceptions before changing this boundary.

## 2. Repetition and reuse
- Important · aichat/server/rules.py:142,148,153,335. Repeated shallow copies leave the roles array shared. Use detached snapshots for returned records and callbacks.

## 3. Object design
- Important · aichat/server/rules.py:118,149,272. A callback clearing roles changed what later observers and the store saw. Reproduced and fixed with independent deep copies for each callback and public snapshot. All 33 rule tests passed.

## 4. Overall quality
- Pre-existing · tests/test_rule_isolation.py:19. Optional store lookups produced four test type errors. Narrow each result explicitly so a missing record fails at the lookup. The rule store passed analysis.

## 5. Risk checks
- Important · aichat/server/rules.py:187,268,334. Encoding failure on a lone surrogate left an unsaved active record and advanced epoch in memory. Reproduced and fixed both create and edit rollback. Serialize epoch reads with the write lock. All 34 rule tests passed. Atomic UTF-8 writes and original paths remain unchanged.

## 6. Bugs and coverage
- Pre-existing · requirements.txt:1–4. Broad FastAPI and HTTP client ranges already emit TestClient deprecation warnings. Validate a locked CI combination before changing runtime support. Retain legacy migration in aichat/server/rules.py:68 because list-format input is still supported. The clean starting tree excluded live config.

### Phase 6 verification
- Important · tests/test_config_layout.py:35, tests/test_decision_mail_relay.py:50, tests/test_migrate_mcp_settings.py:29. Five assertions compared Windows temporary directory spellings with different capitalization. Resolve fixture roots just as production does. All three test modules passed on rerun, 65 run with two skips. Launcher and attachment checks remain strict.

### Phase 6 regression and recovery
- Important · aichat/server/archive.py:504, aichat/server/rules.py:253. Returning detached proposals exposed an archive caller that mutated a returned ID. A second import duplicated rules. Replaced the private mutation and multiple writes with a single locked restore that preserves identity, role audience and status. Invalid audiences count as conflicts and never become global rules. All 18 archive and 34 rule tests passed after correction.
