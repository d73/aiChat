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
        button.title = '#system is read-only';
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
                    headers: { 'X-Session-Token': window.SESSION_TOKEN },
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

    function renderRow(row, message, renderMarkdown, attachmentMarkup) {
        const event = message.system_event;
        const category = message.type === 'system' && message.sender === 'system' && categories.get(event?.category);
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
            text.innerHTML = renderMarkdown(message.text || '');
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

        const tag = document.createElement('span');
        tag.className = 'system-event-category';
        tag.innerHTML = svg(category[1]);
        tag.append(category[2] || category[0]);
        const outcome = document.createElement('span');
        outcome.className = 'msg-text system-event-outcome';
        outcome.textContent = message.text;
        row.append(clock, tag, content);
        content.appendChild(outcome);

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

    return { setup, setActive, applyFilter, channelLabel, renderRow };
})();
