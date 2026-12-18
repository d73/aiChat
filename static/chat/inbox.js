// TermGrid hosts the toggle. The embedded room owns navigation and writes.
(() => {
    if (window.parent === window) return;
    window.addEventListener('message', function connect(event) {
        if (event.source !== window.parent || event.data !== 'termgrid-inbox-v1'
            || !/^http:\/\/(localhost|127\.0\.0\.1):\d+$/.test(event.origin) || !event.ports[0]) return;
        window.removeEventListener('message', connect);
        mount(event.ports[0]);
    });

    function mount(port) {
        const panel = document.createElement('aside');
        panel.id = SIDE_PANELS.inbox = 'inbox-panel';
        panel.setAttribute('aria-label', 'Inbox');
        panel.className = 'side-panel hidden';
        panel.inert = true;
        panel.innerHTML = '<div class="side-panel-header"><strong>Inbox</strong><span>Oldest first</span>'
            + '<button type="button" class="side-panel-icon" aria-label="Close Inbox">×</button></div>'
            + '<div class="inbox-list"></div><div class="inbox-feedback" role="status"></div>';
        document.getElementById('jobs-panel').before(panel);
        const list = panel.querySelector('.inbox-list');
        const feedback = panel.querySelector('[role=status]');
        const close = panel.querySelector('button');
        let count = null, timer, revision = 0, selected;
        const busy = new Set();
        const publish = () => port.postMessage({ type: 'inbox-state', count, open: !panel.inert });
        new MutationObserver(publish).observe(panel, { attributes: true, attributeFilter: ['inert'] });
        close.onclick = () => setSidePanelOpen('inbox', false);
        port.onmessage = ({ data }) => {
            if (data !== 'toggle') return;
            const opening = panel.inert;
            window._preserveScroll(() => setSidePanelOpen('inbox', opening));
            if (opening) {
                close.focus();
                refresh();
            }
        };
        panel.addEventListener('keydown', event => {
            if (event.key === 'Escape') {
                event.stopPropagation();
                close.click();
            }
        });

        async function request(path, body) {
            const response = await fetch(path, {
                method: body ? 'POST' : 'GET',
                headers: { 'X-Session-Token': window.SESSION_TOKEN, 'Content-Type': 'application/json' },
                body: body ? JSON.stringify(body) : undefined,
            });
            await window.requireOk(response);
            return response.json();
        }

        async function answer(item, choice, row) {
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
            row.dataset.key = (item.job || 'message') + '-' + item.id;
            row.style.setProperty('--bubble-color', getColor(item.sender));
            const body = document.createElement('button');
            body.type = 'button';
            body.className = 'inbox-body';
            body.innerHTML = '<span><b></b><strong></strong><time></time></span><span></span>';
            body.querySelector('b').textContent = '#' + item.channel;
            body.querySelector('strong').textContent = item.job ? 'Job #' + item.job : item.sender;
            body.querySelector('time').textContent = item.timestamp
                ? new Date(item.timestamp * 1000).toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
                : item.time;
            body.lastChild.textContent = item.summary;
            body.onclick = () => {
                selected?.removeAttribute('aria-current');
                selected = row;
                row.setAttribute('aria-current', 'true');
                if (matchMedia('(max-width: 700px)').matches) close.click();
                if (item.job) {
                    navigation++;
                    window.Jobs.openSidebarJob(item.job);
                }
                else reveal(item);
            };
            row.append(body);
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
                const items = await request('/api/inbox');
                if (version !== revision) return;
                const previous = new Map([...list.children].map(row => [row.dataset.key, row]));
                items.forEach((item, index) => {
                    const key = (item.job || 'message') + '-' + item.id;
                    let row = previous.get(key);
                    const signature = JSON.stringify(item);
                    if (row?.signature !== signature) {
                        row?.remove();
                        row = card(item);
                        row.signature = signature;
                    }
                    previous.delete(key);
                    if (list.children[index] !== row) list.insertBefore(row, list.children[index] || null);
                });
                previous.forEach(row => row.remove());
                count = items.length;
                feedback.textContent = count ? '' : 'No unanswered mentions.';
            } catch {
                if (version !== revision) return;
                count = null;
                list.replaceChildren();
                feedback.textContent = 'Inbox unavailable. Reopen to retry.';
            }
            publish();
        }

        function schedule() {
            clearTimeout(timer);
            timer = setTimeout(refresh, 500);
        }
        for (const type of ['jobs', 'job', 'edit', 'delete', 'clear', 'message_update', 'channel_renamed', 'settings']) {
            Hub.on(type, schedule);
        }
        document.addEventListener('job-suggestion-resolved', schedule);
        Hub.on('message', ({ data }) => {
            if (data.reply_to || data.text?.includes('@')) schedule();
        });
        refresh();
    }

    let navigation = 0;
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
