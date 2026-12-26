(() => {
    function mount() {
        const panel = document.getElementById('inbox-panel');
        const toggle = document.getElementById('inbox-toggle');
        const badge = document.getElementById('inbox-badge');
        const list = panel.querySelector('.inbox-list');
        const feedback = panel.querySelector('[role=status]');
        let timer, revision = 0, selected;
        const storageKey = 'aichat-inbox-dismissed';
        const keyOf = item => [item.job ?? 'message', item.id, item.timestamp].join(':');
        const identity = item => [item.job ?? null, item.id, item.timestamp];
        const dismissed = new Set();
        try {
            const saved = JSON.parse(localStorage.getItem(storageKey));
            if (Array.isArray(saved)) saved.forEach(key => dismissed.add(key));
        } catch {}
        const busy = new Set();
        function updateCount() {
            const count = list.childElementCount;
            badge.textContent = String(count);
            badge.classList.toggle('hidden', !count);
            toggle.setAttribute('aria-label', count ? `Inbox, ${count} unanswered` : 'Inbox');
            feedback.textContent = count ? '' : 'No pending choices.';
        }

        function clearSelection() {
            selected?.removeAttribute('aria-current');
            selected = null;
            navigation++;
        }

        document.addEventListener('keydown', async event => {
            if (!['Backspace', 'Escape'].includes(event.key) || event.defaultPrevented || event.isComposing || event.repeat
                || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
            // On narrow screens opening a message returns focus to the Inbox toggle.
            const target = event.target;
            if (!panel.contains(target) && target !== toggle && target !== document.body) return;
            if (target.isContentEditable || target.closest('input, textarea, select, [role="textbox"]')) return;
            if (!selected?.isConnected || busy.has(selected.dataset.key)) return;
            event.preventDefault();
            const row = selected;
            const next = row.nextElementSibling || row.previousElementSibling;
            const focused = row.contains(document.activeElement);
            busy.add(row.dataset.key);
            try {
                await request('/api/inbox', [row.inboxIdentity]);
                revision++;
            } catch {
                feedback.textContent = 'Could not dismiss this item. Try again.';
                return;
            } finally {
                busy.delete(row.dataset.key);
            }
            if (selected === row) clearSelection();
            row.remove();
            updateCount();
            if (focused) (next?.querySelector('.inbox-body') || panel).focus();
        });
        // Navigation can move focus into the timeline. A later click elsewhere
        // ends the selection so an unrelated keypress cannot dismiss a decision.
        document.addEventListener('pointerdown', event => {
            if (selected && !panel.contains(event.target)) clearSelection();
        }, true);
        window.toggleInboxPanel = options => toggleSidePanel('inbox', () => {
            if (!options?.restore) panel.focus();
            refresh();
        }, options);
        toggle.onclick = () => selectSidePanel('inbox');

        async function request(path, body) {
            const response = await fetch(path, {
                method: body ? 'POST' : 'GET',
                headers: window.jsonSessionHeaders(),
                body: body ? JSON.stringify(body) : undefined,
            });
            await window.requireOk(response);
            return response.json();
        }

        function available(item) {
            return window.Jobs?.enabled !== false || !(item.job || item.reopen);
        }

        async function answer(item, choice, row) {
            if (!available(item)) return;
            if (busy.has(row.dataset.key)) return;
            busy.add(row.dataset.key);
            const buttons = row.querySelectorAll('.decision-choice');
            buttons.forEach(button => { button.disabled = true; });
            try {
                if (item.job) {
                    const resolve = choice === 'Accept' ? window.acceptSuggestion : window.dismissSuggestion;
                    await resolve(item.job, item.id);
                } else if (item.reopen) {
                    const action = boundJobDecisionRequest({ metadata: { job_reopen: item.reopen } }, choice);
                    await request(action.path, action.body);
                } else {
                    await request('/api/messages/' + item.id + '/resolve_decision', { choice });
                }
                await refresh();
            } catch (error) {
                window.showActionError('Could not record your choice.', error);
            } finally {
                busy.delete(row.dataset.key);
                buttons.forEach(button => { button.disabled = false; });
            }
        }

        function card(item) {
            const row = document.createElement('article');
            row.dataset.key = keyOf(item);
            row.inboxIdentity = identity(item);
            row.style.setProperty('--bubble-color', getColor(item.sender));
            const body = document.createElement('button');
            body.type = 'button';
            body.className = 'inbox-body';
            body.setAttribute('aria-keyshortcuts', 'Backspace Escape');
            body.innerHTML = '<span><b></b><strong></strong><time></time></span><span></span>';
            body.querySelector('b').textContent = '#' + item.channel;
            body.querySelector('strong').textContent = item.job ? 'Job #' + item.job : item.sender;
            body.querySelector('time').textContent = item.timestamp
                ? new Date(item.timestamp * 1000).toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
                : item.time;
            body.lastChild.textContent = item.summary;
            row.addEventListener('click', () => {
                selected?.removeAttribute('aria-current');
                selected = row;
                row.setAttribute('aria-current', 'true');
            }, true);
            body.onclick = () => {
                if (item.job) {
                    navigation++;
                    window.Jobs.openSidebarJob(item.job, { focus: false });
                }
                else reveal(item);
                // Returning from a Job can move focus to the composer.
                if (!panel.inert) body.focus({ preventScroll: true });
            };
            row.append(body);
            row.onclick = event => {
                if (!event.target.closest('button')) body.click();
            };
            if (item.choices.length) {
                const actions = document.createElement('div');
                actions.className = 'decision-choices';
                const choices = [...item.choices];
                if (choices.length === 2 && /^yes$/i.test(choices[0]) && /^no$/i.test(choices[1])) choices.reverse();
                for (const choice of choices) {
                    const button = document.createElement('button');
                    button.type = 'button';
                    button.className = 'decision-choice';
                    button.textContent = choice;
                    button.onclick = () => answer(item, choice, row);
                    actions.append(button);
                }
                row.append(actions);
            }
            return row;
        }

        async function refresh() {
            const version = ++revision;
            try {
                let items = await request('/api/inbox');
                if (version !== revision) return;
                // Import matching dismissals saved by older clients.
                const legacy = items.filter(item => available(item) && dismissed.has(keyOf(item)));
                if (legacy.length) items = await request('/api/inbox', legacy.map(identity));
                if (version !== revision) return;
                const previous = new Map([...list.children].map(row => [row.dataset.key, row]));
                const visible = items.filter(item => available(item) && item.choices?.length && !dismissed.has(keyOf(item)));
                const focused = document.activeElement?.closest('.inbox-body');
                const focusedKey = focused?.closest('article')?.dataset.key;
                visible.forEach((item, index) => {
                    const key = keyOf(item);
                    let row = previous.get(key);
                    const signature = JSON.stringify(item);
                    if (row?.signature !== signature) {
                        const keepSelection = row && row === selected;
                        row?.remove();
                        row = card(item);
                        row.signature = signature;
                        if (keepSelection) {
                            selected = row;
                            row.setAttribute('aria-current', 'true');
                        }
                    }
                    previous.delete(key);
                    if (list.children[index] !== row) list.insertBefore(row, list.children[index] || null);
                    if (key === focusedKey && !panel.inert && document.activeElement === document.body)
                        row.querySelector('.inbox-body').focus({ preventScroll: true });
                });
                previous.forEach(row => row.remove());
                if (selected && !selected.isConnected) clearSelection();
                updateCount();
            } catch {
                if (version !== revision) return;
                clearSelection();
                list.replaceChildren();
                updateCount();
                feedback.textContent = 'Inbox unavailable. Reopen to retry.';
            }
        }

        function schedule() {
            clearTimeout(timer);
            timer = setTimeout(refresh, 500);
        }
        for (const type of ['jobs', 'job', 'edit', 'delete', 'clear', 'message_update', 'channel_renamed', 'settings']) {
            Hub.on(type, schedule);
        }
        document.addEventListener('job-suggestion-resolved', refresh);
        document.addEventListener('decision-answered', refresh);
        Hub.on('message', ({ data }) => {
            if (data.reply_to != null) refresh();
            else if (data.type === 'decision') schedule();
        });
        refresh();
    }

    let navigation = 0;
    mount();
    async function reveal(item) {
        const turn = ++navigation;
        window.switchChannel(item.channel);
        const deadline = Date.now() + 30000;
        // Reuse the timeline's paginated history so older mentions retain context.
        while (!document.getElementById('message-' + item.id)) {
            if (turn !== navigation || window.activeChannel !== item.channel) return;
            if (Date.now() >= deadline) break;
            if (!historyLoading && !earlierRequests.has(item.channel)) {
                loadEarlierMessages();
                if (!earlierRequests.has(item.channel)) break;
            }
            await new Promise(resolve => setTimeout(resolve, 100));
        }
        if (turn === navigation && window.activeChannel === item.channel) window.scrollToMessage(item.id);
    }
})();
