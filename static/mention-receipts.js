(() => {
    const labels = {
        sent: '• Sent', delivered: '✓ Delivered', seen: '✓ Seen', replied: '✓✓ Replied',
        working: '● Working', queued: '◷ Pending delivery',
        quota_paused: '⏸ Quota paused', on_leave: '⏸ On leave',
        not_delivered: '⚠ Not delivered', not_read: '⚠ Not read yet'
    };
    const reasons = { busy: 'pane busy', offline: 'offline', unavailable: 'unavailable' };
    const requests = new Map();
    const metadata = new WeakMap();
    let groups = new Map();
    let timer, loading, dirty, lastPresence;
    const keyOf = (job, channel, id) => JSON.stringify([job || '', job ? '' : channel || 'general', id]);

    function node(tag, text) {
        const el = document.createElement(tag);
        el.textContent = text;
        return el;
    }

    function button(label, action) {
        const el = node('button', label);
        el.type = 'button';
        el.addEventListener('click', event => {
            event.stopPropagation();
            if (el.getAttribute('aria-disabled') !== 'true') action();
        });
        return el;
    }

    async function resend(row) {
        if (requests.get(row.key) === 'sending') return;
        requests.set(row.key, 'sending');
        render();
        try {
            const response = await fetch('/api/mention-receipts/' + encodeURIComponent(row.key), {
                method: 'POST', headers: { 'X-Session-Token': window.__SESSION_TOKEN__ }
            });
            if (!response.ok) throw new Error();
            const status = (await response.json()).pending ? 'pending' : 'done';
            requests.set(row.key, status);
            if (status === 'pending' || row.warning === 'not_delivered') {
                setTimeout(() => {
                    if (requests.get(row.key) === status) {
                        requests.delete(row.key);
                        render();
                    }
                }, 30000);
            }
            await refresh();
        } catch {
            requests.set(row.key, 'error');
        }
        render();
    }

    function paint(host) {
        const info = metadata.get(host);
        if (!info) return;
        const rows = groups.get(info.key) || [];
        const now = Date.now();
        const states = rows.map(row => row.warning && now >= row.deadline ? row.warning : row.state);
        const signature = JSON.stringify([rows.map(r => [r.key, r.name, r.reason, r.reminded, requests.get(r.key)]),
            states, info.open]);
        if (info.signature === signature) return;
        info.signature = signature;
        host.hidden = !rows.length;
        const focused = host.contains(document.activeElement) && document.activeElement.dataset.action;
        host.replaceChildren();
        if (!rows.length) return;
        const alerts = rows.filter((r, i) => r.warning && states[i] === r.warning);
        const summary = info.all || rows.length > 3;
        if (summary) {
            if (info.open) {
                const count = node('span', alerts.length ? alerts.length + (alerts.length === 1 ? ' needs attention' : ' need attention') : rows.length + ' recipients');
                if (alerts.length) count.className = 'receipt-attention';
                host.append(count);
            } else {
                for (const state of new Set(states)) {
                    const count = states.filter(s => s === state).length;
                    const total = node('span', labels[state].replace(' ', ' ' + count + ' '));
                    total.dataset.state = state;
                    if (state.startsWith('not_')) total.setAttribute('role', 'status');
                    host.append(total);
                }
            }
            if (!info.open) {
                const pending = rows.filter((_, i) => ['queued', 'sent', 'not_delivered'].includes(states[i]));
                if (pending.length) host.append(node('span', 'Pending · ' + pending.map(row => row.name).join(', ')));
            }
            const details = button(info.open ? 'Details ▴' : 'Details ▾', () => {
                info.open = !info.open;
                paint(host);
            });
            details.dataset.action = 'details';
            details.setAttribute('aria-expanded', String(info.open));
            host.append(details);
            if (alerts.length) {
                const bulk = button('Resend unread', () => {
                    info.open = true;
                    alerts.filter(r => !['sending', 'pending', 'done'].includes(requests.get(r.key))).forEach(resend);
                });
                bulk.dataset.action = 'bulk';
                if (alerts.every(r => ['sending', 'pending', 'done'].includes(requests.get(r.key)))) {
                    bulk.setAttribute('aria-disabled', 'true');
                }
                host.append(bulk);
            }
        }
        if (!summary || info.open) rows.forEach((row, i) => {
            const state = states[i];
            const reason = state === 'not_delivered' && reasons[row.reason];
            const label = labels[state] + (reason ? ' (' + reason + ')' : '');
            const line = node('span', summary ? '' : label + ' · ' + row.name);
            line.dataset.state = state;
            if (summary) {
                line.className = 'receipt-detail';
                line.append(node('strong', row.name), node('span', label));
            }
            if (row.reminded && ['sent', 'delivered', 'queued'].includes(state)) line.append(' · Reminder queued');
            if (alerts.includes(row)) {
                line.setAttribute('role', 'status');
                const status = requests.get(row.key);
                if (status === 'error') {
                    line.dataset.state = 'error';
                    line.append(' · ⚠ Resend failed');
                }
                const action = button(({ sending: 'Resending…', error: 'Retry', pending: 'Already queued',
                    done: 'Reminder queued' })[status] || 'Resend', () => resend(row));
                action.dataset.action = row.key;
                if (status && status !== 'error') action.setAttribute('aria-disabled', 'true');
                action.setAttribute('aria-label', action.textContent + ' @' + row.name);
                line.append(' ', action);
            }
            host.append(line);
        });
        if (focused) {
            const replacement = Array.from(host.querySelectorAll('button')).find(b => b.dataset.action === focused);
            const fallback = host.querySelector('[data-action="details"]') || host;
            (replacement || fallback).focus({preventScroll: true});
        }
    }

    function render() {
        document.querySelectorAll('.mention-receipts').forEach(paint);
    }

    function apply(rows) {
        const now = Date.now();
        groups = new Map();
        for (const row of rows) {
            const key = keyOf(row.job, row.channel, row.message);
            if (!groups.has(key)) groups.set(key, []);
            row.deadline = now + row.remaining * 1000;
            groups.get(key).push(row);
        }
        clearTimeout(timer);
        applyDeadlines();
    }

    function applyDeadlines() {
        render();
        let next = Infinity;
        const now = Date.now();
        for (const rows of groups.values()) for (const row of rows) {
            if (row.warning && row.deadline > now) next = Math.min(next, row.deadline);
        }
        if (Number.isFinite(next)) timer = setTimeout(applyDeadlines, next - now + 1);
    }

    async function refresh() {
        if (!window.__SESSION_TOKEN__) return;
        if (loading) { dirty = true; return; }
        loading = true;
        try {
            const response = await fetch('/api/mention-receipts', {headers: {'X-Session-Token': window.__SESSION_TOKEN__}});
            if (response.ok) apply(await response.json());
            else if (response.status === 403) apply([]);
        } catch { /* Reconnect or the next change refreshes the snapshot. */ }
        finally {
            loading = false;
            if (dirty) { dirty = false; void refresh(); }
        }
    }

    function attach(parent, msg, job = '') {
        const host = document.createElement('div');
        host.className = 'mention-receipts';
        host.tabIndex = -1;
        host.setAttribute('aria-live', 'off');
        metadata.set(host, {key: keyOf(job, msg.channel, msg.id), all: /@all\b/i.test(msg.text || ''), open: false});
        parent.append(host);
        paint(host);
    }
    function presence(data) {
        const signature = JSON.stringify(Object.entries(data || {}).map(([name, a]) =>
            [name, a.available, a.managed_status, !!a.quota_pause]));
        if (signature === lastPresence) return;
        lastPresence = signature;
        void refresh();
    }
    window.MentionReceipts = {attach, refresh, presence};
})();
