# aiChat on Windows with WSL retained

Static inventory of ef157508195223dbe4a7d1941c14a9876a174a0e for #aichat message 6162. Line numbers refer to that revision. No live WSL session was exercised.

## 1. Protect WSL before deleting Linux code

No dedicated WSL adapter or explicit WSL detection surfaced in tracked source. A Python process inside a distro takes the Linux branch. A Windows wrapper running a guest command takes the Windows branch. Preserve both paths until the actual launch chain is verified.

- **Important — environment loss.** All 15 scripts in `macos-linux/` remove a local `.venv` if they cannot execute `.venv/bin/python` (start.sh:16–19, start_codex.sh:16–19, start_api_agent.sh:24–27). A distro launched in a shared checkout can delete the Windows environment under Scripts. Before testing there, give the guest a separate environment and fail safely on a mismatch. Test with a disposable Windows sentinel and confirm it survives. Avoid running these scripts against the live checkout.
- **Important — unintended second server.** All 14 agent scripts call start.sh with --ensure-agent-server (start_codex.sh:42, start_api_agent.sh:50). If the probe reports an available port, start.sh:102–134 can start a Linux server, including a headless fallback. A guest that cannot see the Windows host could start its own server. For Windows-host operation, preserve the readiness check and have guest agents report an unreachable host without starting another server. Verify endpoint and token handling without broadening network access.
- **Important — agent delivery.** aichat/wrappers/wrapper.py:565–595 dispatches to wrapper_unix.py:75–216 for tmux input, activity checks and agent lifecycle on Linux. Removing this breaks in-distro agents. Retain the shared screen classifiers, Windows runner, managed bridge checks and API agent entry point. Test one real guest mention, paste and Enter, activity, reconnect and shutdown before narrowing the dispatcher.

## 2. Remove macOS-specific behavior first

| Location | Candidate and check |
| --- | --- |
| macos-linux/start.sh:108–110 | Remove Darwin Terminal AppleScript. Keep the remaining shell conditional valid and test the readiness probe. |
| macos-linux/start_antigravity.sh:11 | Drop the Homebrew search directory after checking guest CLI resolution. Keep ordinary Linux and user bin paths. |
| aichat/wrappers/wrapper_unix.py:48–52 | Remove the Darwin brew hint. Keep the missing-tmux diagnostic for guests. |
| aichat/server/web_routes/runtime.py:114–120 | Retire Finder open and open -R. Preserve Explorer file selection and directory opening. Test both cases in tests/test_python_reuse_contracts.py:23. |

## 3. Windows host simplifications after guest verification

- **Desktop and API.** macos-linux/start.sh:110–116 launches gnome-terminal, xterm or a background server. Retire these with Linux server startup. Remove xdg-open in aichat/server/web_routes/runtime.py:120 once only Windows serves requests. Trace /api/platform at lines 108–110 and 154 through static/chat.js:4 and static/chat/render.js:66–67,104–109,123. The Windows UI already skips Unix link decoration. Check external callers before retiring the endpoint. Preserve guest path text and Markdown handling. Test tests/test_path_linkify.py and tests/browser/markdown_render.py.
- **Local paths and executables.** aichat/server/channel_work_folders.py:34–67,132–155 has POSIX path and Git lookup branches. aichat/server/ai_usage_probes.py:106 selects bare executable names on Unix. Keep Windows local-drive, network-path and reparse safeguards. Guest path display does not authorize opening a network path. Keep explicit unsupported-platform errors in windows/start_team.py:278 and native Windows modules. Preserve managed port checks in aichat/server/run.py:137.
- **Locks and permissions.** Trace guest imports before dropping fcntl in aichat/common/atomic_io.py:26–33, config_file_access.py:76–133 and web_ports.py:103–110. Keep Windows locking, exclusive binds, ACL checks and ReplaceFileW in mcp_settings.py:59–70. Test contention, failed replacement and access preservation. Do not assume Windows and guest locks coordinate on shared files.
- **Recovery.** Review aichat/common/rotation.py:474–502, aichat/server/startup_rules_import.py:22 and tools/migrate_upload_layout.py:100–124 for unsupported-host fallbacks, FIFO handling and POSIX directory sync. Preserve old age records, regular-file validation, file flushes, no-overwrite publication and rollback tests.
- **Leave portable data alone.** Plugin URL paths (aichat/server/plugin_host.py:138), slash-normalized manifests and Windows CLI arguments (windows/start_team.py:378), timestamps and remote browser keyboard handling do not imply support for a Unix server.

## 4. Keep distribution, checks and docs aligned

1. tools/build_release.py:128,139–153 explicitly includes the Unix wrapper and 15 shell scripts. Change this list with any eventual moves or removals and verify tests/test_build_release.py. No direct Mac/Linux-only dependency was identified in requirements.txt. Retain the Windows tzdata marker.
2. Separate Darwin fixtures from Linux guest tests in tests/test_wrapper_platform.py:61,124 and tests/test_readiness.py:38. Keep tests/test_wrapper_unix_inject.py, test_inject_transport.py, test_wrapper_activity.py, test_screen_state.py, test_identity_contract.py and browser/wrapper_startup_role.py under tests while guest wrappers remain. Check tests/test_config_layout.py:403–406 for script expectations.
3. .github/workflows/checks.yml:19,39–42 can drop the macOS runner and related comment. Keep Windows Pyright, Node and pytest checks. Keep Linux coverage for guest code until a real WSL smoke check covers startup, host reachability, input and clean exit. Ubuntu CI alone cannot verify Windows interop.
4. Update README.md:3,57–93,207,345,550–553,739–740,778–801 and docs/architecture.svg:63 to describe the Windows host and verified guest workflow. Preserve historical reviews.
