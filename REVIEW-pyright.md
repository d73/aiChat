# Pyright baseline by file

The findings below record the original review. The cleanup branch cleared the package diagnostics on all three Pyright platform targets. The Checks workflow reruns the package check and test suites on each operating system.

## Reproduce the checks

Use a clean Python 3.13 environment and Node 24. From the checkout root, run

```sh
python -m pip install -r requirements.txt -c tests/constraints.txt pytest==9.0.3
npx --yes pyright@1.1.414 aichat
node --test tests/frontend_foundation.test.mjs
python -m pytest -q --tb=short tests
```

For the loopback suites, set AICHAT_RUN_PARITY to 1 and AICHAT_PARITY_TEMP to an existing writable scratch directory before running pytest. The tests use temporary data and child servers. CI enables both options. Native Windows locking coverage runs on Windows.

## Original diagnostics

All 405 diagnostics below are pre-existing. Pyright 1.1.414 produced identical messages at the same locations on b558066 and 7e2677a after normalizing the checkout directory. These are static findings. See phase 7 for the risk assessment and recommended changes.

| File | Count | Lines |
|---|---:|---|
| [aichat/server/app.py](aichat/server/app.py) | 115 | 200, 207, 208, 210, 211, 239, 242, 270, 284, 285, 499, 509, 720, 734, 735, 736, 738, 883, 1015, 1159, 1161, 1164, 1166, 1178, 1184, 1189, 1272, 1277, 1280, 1282, 1297, 1298, 1304, 1342, 1347, 1360, 1375, 1377, 1380, 1397, 1404, 1410, 1425, 1427, 1430, 1451, 1452, 1457, 1462, 1464, 1466, 1467, 1494, 1497, 1535, 1536, 1549, 1564, 1577, 1621, 1640, 1652, 1678, 1707, 1722, 1723, 1729, 1739, 1741, 1742, 1764, 1771, 1774, 1778, 1813, 1816, 1820, 1826, 1836, 1850, 1853, 1855, 1861, 1866, 1912, 1935, 1952, 1970, 1979, 1983, 1998, 2011, 2014, 2017, 2019, 2022, 2041, 2051, 2069, 2081, 2169, 2258, 2295, 2356, 2379, 2391, 2392, 2393, 2398 |
| [aichat/jobs/assignment.py](aichat/jobs/assignment.py) | 53 | 52, 61, 62, 82, 83, 84, 117, 125, 127, 154, 163, 164, 166, 198, 200, 217, 222, 227, 284, 285, 324, 325, 329, 335, 354, 361, 362, 365, 367, 369, 370, 374, 376, 384, 385, 400, 402, 403, 405, 416, 421, 425, 440, 459, 494, 503, 510, 518, 520, 522, 540, 541 |
| [aichat/jobs/waiting.py](aichat/jobs/waiting.py) | 42 | 55, 56, 59, 93, 94, 99, 100, 128, 135, 138, 139, 140, 141, 148, 149, 158, 166, 169, 172, 174, 175, 176, 184, 225, 234, 241, 253, 271, 274, 277, 279, 282, 287, 289, 293, 294, 302, 307, 308, 313 |
| [aichat/jobs/repository.py](aichat/jobs/repository.py) | 37 | 141, 184, 189, 241, 246, 268, 486, 496, 513, 530, 531, 533, 537, 696, 744, 760, 766, 767, 811, 835, 846, 857, 865, 963, 970, 976, 1008, 1024, 1027, 1056, 1115, 1178, 1285, 1316, 1319, 1328, 1333 |
| [aichat/server/mcp_bridge.py](aichat/server/mcp_bridge.py) | 25 | 365, 381, 409, 414, 417, 438, 740, 744, 815, 876, 878, 929, 954, 1129, 1144, 1271, 1289, 1337, 1344, 1401, 1622, 1652, 1659, 1665, 1686 |
| [aichat/server/plugin_host.py](aichat/server/plugin_host.py) | 17 | 100, 103, 106, 107, 108, 109, 110, 112, 115, 190, 192 |
| [aichat/server/store.py](aichat/server/store.py) | 16 | 482, 483, 484, 629, 630, 631, 634, 635, 638, 640, 676, 677, 678 |
| [aichat/server/run.py](aichat/server/run.py) | 16 | 169, 176, 256, 270, 311, 404 |
| [aichat/jobs/guard.py](aichat/jobs/guard.py) | 14 | 79, 80, 86, 87, 100, 101, 103, 126, 127, 132, 133, 161, 162, 175 |
| [aichat/server/registry.py](aichat/server/registry.py) | 10 | 371, 376, 382, 383, 385, 387, 393, 395, 916 |
| [aichat/mail/relay.py](aichat/mail/relay.py) | 7 | 366, 367, 383, 558, 575 |
| [aichat/server/web_routes/messaging.py](aichat/server/web_routes/messaging.py) | 6 | 147, 148, 152, 164, 192, 195 |
| [aichat/wrappers/wrapper_unix.py](aichat/wrappers/wrapper_unix.py) | 4 | 203, 212, 213 |
| [aichat/server/startup_page.py](aichat/server/startup_page.py) | 4 | 134, 153, 154, 156 |
| [aichat/wrappers/wrapper_windows.py](aichat/wrappers/wrapper_windows.py) | 4 | 369, 408, 409 |
| [aichat/wrappers/wrapper.py](aichat/wrappers/wrapper.py) | 4 | 370, 403, 995 |
| [aichat/jobs/pins.py](aichat/jobs/pins.py) | 4 | 26, 27, 52, 53 |
| [aichat/mail/request_cleanup.py](aichat/mail/request_cleanup.py) | 3 | 70, 94, 126 |
| [aichat/server/web_routes/jobs.py](aichat/server/web_routes/jobs.py) | 3 | 256, 257, 305 |
| [aichat/jobs/job_service.py](aichat/jobs/job_service.py) | 3 | 123, 181 |
| [aichat/common/config_file_access.py](aichat/common/config_file_access.py) | 3 | 50, 75, 76 |
| [aichat/server/ai_usage_probes.py](aichat/server/ai_usage_probes.py) | 2 | 42, 127 |
| [aichat/mail/attachments.py](aichat/mail/attachments.py) | 2 | 186, 187 |
| [aichat/server/web_socket.py](aichat/server/web_socket.py) | 2 | 225 |
| [aichat/server/ai_usage.py](aichat/server/ai_usage.py) | 2 | 78, 82 |
| [aichat/server/mention_history.py](aichat/server/mention_history.py) | 1 | 145 |
| [aichat/mail/store.py](aichat/mail/store.py) | 1 | 174 |
| [aichat/mail/coordinator.py](aichat/mail/coordinator.py) | 1 | 306 |
| [aichat/server/security.py](aichat/server/security.py) | 1 | 46 |
| [aichat/server/windows_start.py](aichat/server/windows_start.py) | 1 | 32 |
| [aichat/wrappers/pattern_loader.py](aichat/wrappers/pattern_loader.py) | 1 | 305 |
| [aichat/common/role_labels.py](aichat/common/role_labels.py) | 1 | 75 |

## Reproduction

Using the installed runtime environment, run the following from the repository root.

    pyright --pythonpath .venv/Scripts/python.exe aichat

Keep the existing optional service states during startup. Resolve diagnostics by narrowing values at use sites and declaring the interfaces shared between Job mixins. Recheck Windows and POSIX branches separately.
