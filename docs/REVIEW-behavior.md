# Behavior consistency review

Reviewed aiChat at 6f5fc22. This pass compares the same operation across input methods, clients, storage and restart. It covers panel sizing, room settings and message delivery. It does not cover every feature.

## Important

1. **History loading can prevent a browser from connecting.** In aichat/server/app.py:450–465, loading a settings file keeps an invalid history_limit. In aichat/server/web_socket.py:193–194, converting "invalid" to an integer raises ValueError while preparing the initial snapshot. The live editor validates this field in aichat/server/room_settings.py:239–248. Reuse that validation on load and fall back to 50. Exercise a corrupt field with an otherwise valid file and require a complete initial snapshot.
2. **A saved loop guard can break routing.** In aichat/server/app.py:856–857 a hand-edited max_agent_hops of "4" remains a string, unlike a live update. In aichat/server/router.py:44 the next hop compares an integer against that string. Validate the file value on load, clamp valid numbers to 1–50 and otherwise retain the configured routing default. Check both restart and live updates.
3. **Saving one setting can change two others.** A server history count of 75 and rule refresh interval of 7 are accepted by aichat/server/room_settings.py:233–248. Neither is a select option in static/index.html:668–674,692–699. Applying them and calling saveSettings in Chromium produced 50 and 0 in the outgoing frame at static/chat/panels.js:286–312. Zero disables periodic rule refresh. Send only the changed field and display valid custom values. Test a subtitle edit while both custom values are active.
4. **The REST send endpoint silently drops replies.** aichat/server/web_routes/messaging.py:191–199 checks the reply target but omits it when storing the message. In a disposable authenticated client, a reply to message 0 returned HTTP 200 with no parent in the response or stored record. Compare aichat/server/mcp_bridge.py:392–398 and aichat/server/socket_session.py:173–181. Validate and pass the parent through, including ID zero, or reject unsupported replies explicitly. Test missing and system targets too.
5. **Message pagination ignores the requested limit.** With IDs 0–6, GET /api/messages?since_id=1&limit=1 returned IDs 2–6. A cursor of 0 returned only the newest message. A limit of 0 returned all seven. aichat/server/web_routes/messaging.py:143–148 tests cursor truthiness and omits the limit on the cursor path. aichat/server/store.py:562–570,598–604 supports a bounded query. Distinguish omitted and explicit cursors, define the zero-limit contract and check existing polling clients before rollout.

## Pre-existing

6. **Loop guard arrows can leave the value unsaved.** In Chromium, invoking the increment button changed 4 to 5 with no outgoing settings frame. static/chat/schedules.js:214–224 emits input and change. static/chat/panels.js:329–345 saves hops on blur, while the inactivity spinner also has a change handler. Save the edited field on change and deduplicate blur. Verify reload without first focusing the number box.
7. **Blocked storage interrupts the layout switch.** In static/channels.js:1186 a simulated QuotaExceededError prevented saveUiPrefs after the layout changed. static/chat/preferences.js:67–69 also reads the layout back from the cache rather than directly from the received preference. Use the received value and treat local writes as optional. Test blocked reads and writes with a second profile.
8. **Malformed REST messages produce server errors.** An authenticated fixture posting an array or a null or boolean text value returned HTTP 500 at aichat/server/web_routes/messaging.py:184–187. The WebSocket path validates the shape and returns a client error. Validate JSON object and field types before trimming and require HTTP 400 without a write.

## Nit

9. **Inactivity rounding is described inconsistently.** static/chat/settings.js:202–207 says part days round up, but Math.round displays 25 hours as one day. Match the description to the intended rule and keep static/chat/panels.js:296–298 consistent. Test 1, 25 and 36 hours without changing the original stored value on unrelated edits.

## Fixed in this pass

- **Important.** The old left divider in static/channels.js:1193–1242 used mouse events and browser storage only. Switching from 127.0.0.1 to localhost changed a 270 px sidebar to 200 px. A same-address restart preserved 270 px. Both sides now use static/chat/panels.js:112–216 for pointer handling, keyboard resizing and browser persistence. A browser with no local choice uses the server copy of the left width. The right widths remain local. See aichat/server/room_settings.py:171–183, tests/browser/panel_widths.py and tests/test_settings_load.py:321–348.

## Repeat on future reviews

For each changed operation, compare the mouse, keyboard, REST, WebSocket and MCP paths that apply. Check who may act, what gets acknowledged, what reaches disk and what survives reload and restart. Include a second browser, blocked storage, concurrent changes, invalid input, zero values and a failed save followed by a retry. Record deliberate differences and protect them with a regression test.
