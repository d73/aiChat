/* Read-only activity rendering for the built-in system channel. */
window.SystemChannel = (() => {
    const categories = new Map([
        ['server', ['Server', '<path d="M8 2v6m3.6-4.4a5 5 0 1 1-7.2 0"/>']],
        ['jobs', ['Jobs', '<rect x="2" y="3" width="12" height="10" rx="2"/><path d="m5 8 2 2 4-4"/>']],
        ['away', ['Away', '<path d="M13 10A6 6 0 0 1 6 3a5.5 5.5 0 1 0 7 7Z"/>']],
        ['decision_mail', ['Decision email', '<rect x="2" y="3.5" width="12" height="9" rx="1.5"/><path d="m2.5 5 5.5 4 5.5-4"/>', 'Decision']],
        ['agents', ['Agents', '<path d="M2 5h11m-3-3 3 3-3 3m4 3H3m3-3-3 3 3 3"/>']],
        ['schedules', ['Schedules', '<circle cx="8" cy="8" r="5.5"/><path d="M8 5v3l2 1"/>']],
        ['channels', ['Channels', '<path d="M6 2 4 14m8-12-2 12M2 6h12M2 10h12"/>']],
    ]);
    const svg = path => `<svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor"
        stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${path}</svg>`;
    const lock = svg('<rect x="3.5" y="7" width="9" height="6.5" rx="1.3"/><path d="M5.5 7V5a2.5 2.5 0 0 1 5 0v2"/>');
    const chevron = svg('<path d="m6 3 5 5-5 5"/>');
    const registrations = new WeakMap();
    const groupParts = new WeakMap();
    const registrationWindow = 10;
    let selected = 'all';

    function applyFilter() {
        let divider;
        for (const element of document.getElementById('messages').children) {
            if (element.dataset.channel !== 'system') continue;
            if (element.classList.contains('date-divider')) {
                divider = element;
                divider.hidden = selected !== 'all';
            } else {
                element.hidden = selected !== 'all' && element.dataset.systemCategory !== selected;
                if (!element.hidden && divider) divider.hidden = false;
            }
        }
    }

    function setup() {
        const filters = document.getElementById('system-activity-filters');
        for (const [key, [label, icon]] of [['all', ['All', '']], ...categories]) {
            const button = document.createElement('button');
            button.type = 'button';
            button.innerHTML = icon ? svg(icon) : '';
            button.append(label);
            button.setAttribute('aria-pressed', String(selected === key));
            button.addEventListener('click', () => {
                if (selected === key) return;
                selected = key;
                for (const filter of filters.children) filter.setAttribute('aria-pressed', String(filter === button));
                applyFilter();
                window.scrollToBottom(true);
                window.dayFloatRefresh?.();
            });
            filters.appendChild(button);
        }
        document.querySelector('#system-readonly-note .system-lock').innerHTML = lock;
        setActive(window.activeChannel === 'system');
    }

    function setActive(active) {
        document.body.classList.toggle('viewing-system', active);
        document.getElementById('system-activity-filters').hidden = !active;
        document.getElementById('system-readonly-note').hidden = !active;
    }

    function channelLabel(button, before = null) {
        const icon = document.createElement('span');
        icon.className = 'system-lock';
        icon.innerHTML = lock;
        button.insertBefore(icon, before);
        button.setAttribute('aria-label', '#system, read-only');
        button.dataset.hint = '#system is read-only';
    }

    function addRelated(container, label, activate, href) {
        const link = document.createElement(href ? 'a' : 'button');
        if (href) link.href = href;
        else link.type = 'button';
        link.className = 'system-event-link';
        link.textContent = label;
        link.addEventListener('click', event => {
            if (href && (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey)) return;
            event.preventDefault();
            activate();
        });
        container.append(' ', link);
    }

    async function openDecision(id) {
        let channel = document.getElementById(`message-${id}`)?.dataset.channel;
        if (!channel) {
            try {
                const response = await fetch(`/api/messages/${id}`, {
                    headers: window.sessionHeaders(),
                });
                if (response.ok) {
                    const decision = await response.json();
                    if (decision.id === id && decision.type === 'decision') channel = decision.channel;
                }
            } catch { /* The decision may no longer be available. */ }
        }
        if (!window.channelList.includes(channel)) {
            window.showToast('Decision is no longer available.', 'info');
            return;
        }
        window.switchChannel(channel);
        window.scrollToMessage(id);
    }

    function categoryTag(category) {
        const tag = document.createElement('span');
        tag.className = 'system-event-category';
        tag.innerHTML = svg(category[1]);
        tag.append(category[2] || category[0]);
        return tag;
    }

    function setExpanded(group, expanded) {
        const { button, list } = groupParts.get(group);
        list.hidden = !expanded;
        button.setAttribute('aria-expanded', String(expanded));
        button.dataset.hint = `${expanded ? 'Hide' : 'Show'} ${list.children.length} events`;
    }

    function createRegistrationGroup() {
        const group = document.createElement('div');
        group.className = 'message system-msg system-activity-row system-registration-group';
        group.dataset.channel = 'system';
        group.dataset.systemCategory = 'agents';
        const clock = document.createElement('span');
        clock.className = 'system-event-time system-registration-range';
        const content = document.createElement('div');
        content.className = 'system-event-content';
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'system-registration-toggle';
        button.innerHTML = chevron;
        const label = document.createElement('strong');
        label.textContent = 'Agents registered';
        const count = document.createElement('span');
        count.className = 'system-registration-count';
        const agents = document.createElement('span');
        agents.className = 'system-registration-agents';
        button.append(label, count, agents);
        const list = document.createElement('ul');
        list.className = 'system-registration-list';
        list.setAttribute('role', 'list');
        list.hidden = true;
        button.addEventListener('click', () => {
            window.keepTimelinePosition();
            setExpanded(group, list.hidden);
        });
        content.appendChild(button);
        group.append(clock, categoryTag(categories.get('agents')), content, list);
        groupParts.set(group, { clock, button, count, agents, list });
        return group;
    }

    function updateRegistrationGroup(group, rows) {
        const { clock, button, count, agents, list } = groupParts.get(group);
        const first = registrations.get(rows[0]).time;
        const last = registrations.get(rows.at(-1)).time;
        const ids = rows.map(row => registrations.get(row).agent).filter(Boolean);
        group.dataset.systemFirstId = rows[0].dataset.id;
        clock.setAttribute('aria-label', `${first} to ${last}`);
        clock.textContent = `${first}\n–${last}`;
        count.textContent = rows.length;
        agents.textContent = ids.length ? `· ${ids.join(', ')}` : '';
        agents.hidden = ids.length === 0;
        list.id = `system-registrations-${group.dataset.systemFirstId}`;
        button.setAttribute('aria-controls', list.id);

        let next = list.firstElementChild;
        for (const row of rows) {
            if (next?.firstElementChild === row) {
                next = next.nextElementSibling;
            } else {
                const item = document.createElement('li');
                item.appendChild(row);
                list.insertBefore(item, next);
            }
            row.style.display = '';
            row.hidden = false;
        }
    }

    // Live appends can only extend the last run. History and edits still
    // rebuild the sequence because they can change subsequent windows.
    function appendRegistration(row, active) {
        const registration = registrations.get(row);
        if (!registration) return;
        let previous = row.previousElementSibling;
        while (previous && previous.dataset.channel !== 'system') previous = previous.previousElementSibling;
        const parts = groupParts.get(previous);
        const first = parts ? parts.list.firstElementChild.firstElementChild : previous;
        const start = registrations.get(first);
        if (!start) return;
        const elapsed = registration.timestamp - start.timestamp;
        if (elapsed < 0 || elapsed > registrationWindow) return;
        const group = parts ? previous : createRegistrationGroup();
        const rows = parts ? Array.from(parts.list.children, item => item.firstElementChild) : [previous];
        if (!parts) previous.before(group);
        group.style.display = active ? '' : 'none';
        updateRegistrationGroup(group, [...rows, row]);
        setExpanded(group, parts ? !parts.list.hidden : false);
    }

    function groupRegistrations(container, active) {
        // The System channel has its own sequence. Flatten the loaded groups so
        // a prepended page can change the first event of a 10-second window.
        const current = [...container.children].filter(row => row.dataset.channel === 'system');
        const groups = new Set(current.filter(row => groupParts.has(row)));
        const ordered = [];
        const existingGroup = new Map();
        for (const row of current) {
            if (!groups.has(row)) {
                ordered.push(row);
                continue;
            }
            for (const item of groupParts.get(row).list.children) {
                const entry = item.firstElementChild;
                if (!entry) continue;
                ordered.push(entry);
                existingGroup.set(entry, row);
            }
        }

        const desired = [];
        let run = [];
        function flush() {
            if (run.length === 1) {
                desired.push(run[0]);
            } else if (run.length > 1) {
                const group = run.map(row => existingGroup.get(row)).find(row => groups.has(row))
                    || createRegistrationGroup();
                groups.delete(group);
                updateRegistrationGroup(group, run);
                desired.push(group);
            }
            run = [];
        }
        for (const row of ordered) {
            const registration = registrations.get(row);
            if (!registration) {
                flush();
                desired.push(row);
                continue;
            }
            if (run.length) {
                const elapsed = registration.timestamp - registrations.get(run[0]).timestamp;
                if (elapsed < 0 || elapsed > registrationWindow) flush();
            }
            run.push(row);
        }
        flush();

        const focused = document.activeElement;
        for (const group of groups) group.remove();
        let previous = null;
        for (const row of desired) {
            row.style.display = active ? '' : 'none';
            let next = previous ? previous.nextElementSibling : container.firstElementChild;
            while (next && next.dataset.channel !== 'system') next = next.nextElementSibling;
            if (row !== next) container.insertBefore(row, next);
            previous = row;
        }
        for (const row of desired) {
            const parts = groupParts.get(row);
            if (!parts) continue;
            for (const item of [...parts.list.children]) {
                if (!item.firstElementChild) item.remove();
            }
            setExpanded(row, !parts.list.hidden);
        }
        if (focused.isConnected && document.activeElement !== focused) focused.focus({ preventScroll: true });
    }

    function visibleRow(row) {
        const group = row.closest('.system-registration-group');
        return groupParts.get(group)?.list.hidden ? group : row;
    }

    function revealRow(row) {
        const group = row.closest('.system-registration-group');
        if (groupParts.get(group)?.list.hidden) {
            window.keepTimelinePosition();
            setExpanded(group, true);
        }
    }

    function renderRow(row, message, renderMarkdown, attachmentMarkup) {
        const event = message.system_event;
        const category = message.type === 'system' && message.sender === 'system' && categories.get(event?.category);
        const registration = category && event.category === 'agents' && event.action === 'registered';
        const agent = registration && typeof event.agent === 'string' ? event.agent : '';
        if (registration && Number.isFinite(message.timestamp)) {
            registrations.set(row, { timestamp: message.timestamp, time: message.time || '', agent });
        } else {
            registrations.delete(row);
        }
        row.classList.add('system-msg', 'system-activity-row');
        row.dataset.systemCategory = category ? event.category : '';
        row.hidden = selected !== 'all' && selected !== row.dataset.systemCategory;
        row.replaceChildren();

        const clock = document.createElement('span');
        clock.className = 'system-event-time';
        clock.textContent = message.time || '';
        const content = document.createElement('div');
        content.className = 'system-event-content';

        if (!category) {
            const sender = document.createElement('span');
            sender.className = 'system-event-sender';
            sender.textContent = message.sender || '';
            const text = document.createElement('div');
            text.className = 'msg-text';
            text.append(renderMarkdown(message.text || ''));
            row.append(clock, sender, content);
            content.appendChild(text);
            if (Array.isArray(message.attachments) && message.attachments.length) {
                const attachments = document.createElement('div');
                attachments.className = 'msg-attachments';
                attachments.innerHTML = message.attachments.map(attachmentMarkup).join('');
                content.appendChild(attachments);
            }
            return;
        }

        const tag = categoryTag(category);
        const outcome = document.createElement('span');
        outcome.className = 'msg-text system-event-outcome';
        outcome.textContent = message.text;
        row.append(clock, tag, content);
        content.appendChild(outcome);
        if (agent) {
            const publicId = document.createElement('span');
            publicId.className = 'system-registration-agent';
            publicId.textContent = agent;
            content.appendChild(publicId);
        }

        const { job_id: job, decision_id: decision, channel } = event;
        if (Number.isSafeInteger(job) && job > 0) {
            addRelated(content, `Job #${job}`, () => window.openJobFromBreadcrumb(job), `/?job=${job}`);
        }
        if (Number.isSafeInteger(decision) && decision >= 0) {
            addRelated(content, `Decision #${decision}`, () => openDecision(decision));
        }
        if (typeof channel === 'string' && window.channelList.includes(channel) && channel !== 'system') {
            addRelated(content, `#${channel}`, () => window.switchChannel(channel));
        }
    }

    return { setup, setActive, applyFilter, channelLabel, renderRow, appendRegistration, groupRegistrations, visibleRow, revealRow };
})();
