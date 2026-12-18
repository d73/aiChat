(function () {
    'use strict';

    const row = document.getElementById('ai-usage-rings');
    const orderStatus = document.getElementById('ai-usage-order-status');
    const ids = ['claude', 'codex', 'antigravity'];
    const names = { claude: 'Claude', codex: 'Codex', antigravity: 'Gemini' };
    const orderKey = 'aichat.usageRingOrder.v1';
    const svgNS = 'http://www.w3.org/2000/svg';
    const logos = {
        codex: 'M22.28 9.82a5.98 5.98 0 0 0-.52-4.91 6.05 6.05 0 0 0-6.51-2.9A6.07 6.07 0 0 0 4.98 4.18a5.98 5.98 0 0 0-4 2.9 6.05 6.05 0 0 0 .74 7.1 5.98 5.98 0 0 0 .51 4.91 6.05 6.05 0 0 0 6.51 2.9 5.98 5.98 0 0 0 4.5 2.01 6.06 6.06 0 0 0 5.77-4.2 5.99 5.99 0 0 0 4-2.9 6.06 6.06 0 0 0-.73-7.08Zm-9.02 12.61a4.48 4.48 0 0 1-2.88-1.04l.14-.08 4.78-2.76a.8.8 0 0 0 .39-.68v-6.74l2.02 1.17a.07.07 0 0 1 .04.05v5.58a4.5 4.5 0 0 1-4.49 4.5Zm-9.66-4.13a4.47 4.47 0 0 1-.54-3.01l.14.08 4.78 2.76a.77.77 0 0 0 .78 0l5.84-3.37v2.33a.08.08 0 0 1-.03.06l-4.84 2.79a4.5 4.5 0 0 1-6.13-1.64ZM2.34 7.9a4.49 4.49 0 0 1 2.37-1.97V11.6a.77.77 0 0 0 .39.68l5.81 3.35-2.02 1.17a.08.08 0 0 1-.07 0l-4.83-2.79A4.5 4.5 0 0 1 2.34 7.9Zm16.6 3.85-5.84-3.37 2.02-1.16a.08.08 0 0 1 .07 0l4.83 2.79a4.5 4.5 0 0 1-.68 8.11v-5.68a.79.79 0 0 0-.4-.69Zm2.01-3.02-.14-.09-4.77-2.78a.78.78 0 0 0-.79 0L9.41 9.23V6.9a.07.07 0 0 1 .03-.06l4.83-2.79a4.5 4.5 0 0 1 6.68 4.68ZM8.31 12.86l-2.02-1.16a.08.08 0 0 1-.04-.06V6.07a4.5 4.5 0 0 1 7.38-3.45l-.14.08-4.78 2.76a.8.8 0 0 0-.4.68v6.72Zm1.1-2.37 2.6-1.5 2.6 1.5v3l-2.6 1.5-2.6-1.5v-3Z',
        antigravity: 'M12 2C12.9 7.4 16.6 11.1 22 12C16.6 12.9 12.9 16.6 12 22C11.1 16.6 7.4 12.9 2 12C7.4 11.1 11.1 7.4 12 2Z',
    };
    const feedbackText = {
        refreshed: 'Usage updated.',
        partial: 'Some usage readings could not be refreshed.',
        up_to_date: 'Up to date (local cache is fresh).',
        backoff: 'Retry paused after recent error — try again shortly.',
    };
    const resetFormat = new Intl.DateTimeFormat('en-US', {
        timeZoneName: 'short', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit',
    });

    let view;
    let opened;
    let pinned = false;
    let closing;
    let pending;
    let feedback;

    function element(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text) node.textContent = text;
        return node;
    }

    function svg(tag, attrs) {
        const node = document.createElementNS(svgNS, tag);
        for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
        return node;
    }

    function logo(id) {
        const badge = element('span', 'ai-usage-logo');
        const icon = svg('svg', { viewBox: '0 0 24 24', 'aria-hidden': 'true' });
        if (id === 'claude') {
            icon.append(svg('path', {
                d: 'M12 3v18M3 12h18M5.6 5.6l12.8 12.8M18.4 5.6 5.6 18.4',
                stroke: 'currentColor', 'stroke-width': 2.4, 'stroke-linecap': 'round',
            }));
        } else {
            icon.append(svg('path', { d: logos[id], fill: 'currentColor' }));
        }
        badge.append(icon);
        return badge;
    }

    function ring(gauge, radius, width, style) {
        const attrs = { cx: 19, cy: 19, r: radius, 'stroke-width': width, pathLength: 100, transform: 'rotate(-90 19 19)' };
        const track = svg('circle', { ...attrs, class: 'ai-usage-track' });
        const arc = svg('circle', { ...attrs, class: 'ai-usage-arc ' + style });
        gauge.append(track, arc);
        return { track, arc };
    }

    function makeRing(id) {
        const item = element('div', 'agent-usage');
        item.dataset.provider = id;
        item.dataset.reorderable = '';
        const trigger = element('button', 'usage-ring-trigger');
        trigger.type = 'button';
        trigger.setAttribute('aria-expanded', 'false');
        trigger.setAttribute('aria-controls', 'ai-usage-popover-' + id);
        trigger.setAttribute('aria-describedby', 'ai-usage-details-' + id);
        trigger.setAttribute('aria-keyshortcuts', 'Alt+Shift+ArrowLeft Alt+Shift+ArrowRight');
        const gauge = svg('svg', { class: 'ai-usage-gauge', viewBox: '0 0 38 38', fill: 'none', 'aria-hidden': 'true' });
        const rings = [ring(gauge, 17, 2.4, 'ai-usage-outer'), ring(gauge, 12.6, 4.2, 'ai-usage-inner')];
        const marker = element('span', 'ai-usage-marker');
        marker.setAttribute('aria-hidden', 'true');
        trigger.append(gauge, logo(id), marker);

        const popover = element('div', 'ai-usage-popover');
        popover.id = 'ai-usage-popover-' + id;
        popover.hidden = true;
        popover.setAttribute('role', 'group');
        popover.setAttribute('aria-label', names[id] + ' quota details');
        popover.addEventListener('pointerdown', event => event.stopPropagation());
        const header = element('div', 'ai-usage-heading');
        const title = element('strong', '', names[id] + ' Quota');
        const stale = element('span', 'ai-usage-stale', 'Stale');
        const headingLabel = element('div', 'ai-usage-heading-label');
        headingLabel.append(title, stale);
        const age = element('span', 'ai-usage-age');
        const refresh = element('button', 'ai-usage-refresh', '↻ Refresh');
        refresh.type = 'button';
        refresh.setAttribute('aria-label', 'Check AI usage updates');
        refresh.title = 'Check for fresh usage data (uses the local cache when current)';
        const headingActions = element('div', 'ai-usage-heading-actions');
        headingActions.append(age, refresh);
        header.append(headingLabel, headingActions);
        const details = element('div', 'ai-usage-details');
        details.id = 'ai-usage-details-' + id;
        const status = element('div', 'ai-usage-feedback');
        status.setAttribute('role', 'status');
        popover.append(header, details, status);
        item.append(trigger, popover);

        const control = { id, item, trigger, popover, rings, marker, stale, age, refresh, details, status };
        trigger.addEventListener('pointerenter', event => {
            if (event.pointerType !== 'touch' && !row.classList.contains('is-reordering')) show(control, true);
        });
        item.addEventListener('pointerenter', () => clearTimeout(closing));
        item.addEventListener('pointerleave', () => {
            clearTimeout(closing);
            closing = setTimeout(() => {
                if (opened === control && !pinned && !item.contains(document.activeElement)) hide();
            }, 160);
        });
        item.addEventListener('focusin', () => {
            if (!row.classList.contains('is-reordering')) show(control);
        });
        item.addEventListener('focusout', event => {
            if (opened === control && !item.contains(event.relatedTarget)) hide();
        });
        trigger.addEventListener('click', () => {
            if (opened === control && pinned) hide();
            else { show(control); pinned = true; }
        });
        refresh.addEventListener('click', () => { void check(control); });
        return control;
    }

    const controls = Object.fromEntries(ids.map(id => [id, makeRing(id)]));
    let order;
    try { order = JSON.parse(localStorage.getItem(orderKey)); }
    catch { /* Use standard order on inaccessible or invalid storage. */ }
    if (!Array.isArray(order) || new Set(order).size !== ids.length || order.length !== ids.length
        || !order.every(id => ids.includes(id))) order = ids;
    row.append(...order.map(id => controls[id].item));

    setupHorizontalReorder(row, {
        status: orderStatus,
        label: item => names[item.dataset.provider],
        canDrag: () => !opened?.popover.contains(document.activeElement),
        move(item, anchor, after) {
            const trigger = controls[item.dataset.provider].trigger;
            const focused = item.contains(document.activeElement);
            row.insertBefore(item, after ? anchor.nextElementSibling : anchor);
            if (focused) trigger.focus({ preventScroll: true });
            position();
            try { localStorage.setItem(orderKey, JSON.stringify([...row.children].map(node => node.dataset.provider))); }
            catch { /* The new order still applies to this page. */ }
            return true;
        },
    });
    new MutationObserver(() => {
        if (row.classList.contains('is-reordering')) hide();
    }).observe(row, { attributes: true, attributeFilter: ['class'] });

    function position() {
        if (!opened) return;
        const bounds = opened.trigger.getBoundingClientRect();
        const left = Math.max(8, Math.min(bounds.left, innerWidth - opened.popover.offsetWidth - 8));
        opened.popover.style.setProperty('--usage-tooltip-shift', left + 'px');
        opened.popover.style.setProperty('--usage-tooltip-top', (bounds.bottom + 8) + 'px');
    }

    function show(control, fromPointer = false) {
        clearTimeout(closing);
        if (opened === control) return;
        if (fromPointer && opened?.item.contains(document.activeElement)) return;
        hide();
        opened = control;
        control.trigger.setAttribute('aria-expanded', 'true');
        control.popover.hidden = false;
        position();
    }

    function hide() {
        if (!opened) return;
        if (feedback?.control === opened) {
            feedback = undefined;
            opened.status.textContent = '';
        }
        opened.trigger.setAttribute('aria-expanded', 'false');
        opened.popover.hidden = true;
        opened = undefined;
        pinned = false;
    }

    document.addEventListener('pointerdown', event => {
        if (opened && !opened.item.contains(event.target)) hide();
    });
    document.addEventListener('keydown', event => {
        if (!opened || event.key !== 'Escape') return;
        event.preventDefault();
        if (opened.item.contains(document.activeElement)) {
            opened.trigger.focus({ preventScroll: true });
        }
        hide();
    });
    window.addEventListener('resize', position);

    function windowReading(raw, now) {
        if (!raw || !Number.isFinite(raw.usedPercent) || raw.usedPercent < 0 || raw.usedPercent > 100) return null;
        if (raw.resetsAt != null && (!Number.isFinite(raw.resetsAt) || raw.resetsAt <= now)) return null;
        const retainedAt = Number.isFinite(raw.observedAt) && raw.observedAt <= now ? raw.observedAt : null;
        return { left: 100 - raw.usedPercent, resetsAt: raw.resetsAt, retainedAt };
    }

    function elapsedSince(observedAt, now) {
        const minutes = Math.floor((now - observedAt) / 60);
        return minutes ? minutes + 'm ago' : 'just now';
    }

    function render(control) {
        const { id, trigger, item, marker, rings, stale, age, details, refresh, status } = control;
        const now = Date.now() / 1000;
        const reading = view?.providers?.[id];
        const observedAt = reading?.observedAt <= now ? reading.observedAt : null;
        let session = observedAt != null ? windowReading(reading.fiveHour, now) : null;
        const week = observedAt != null ? windowReading(reading.weekly, now) : null;
        const failed = reading?.state === 'error' ||
            (reading?.state === 'stale' && observedAt != null && observedAt < view.attemptedAt);
        if (id === 'codex' && reading?.noFiveHourLimit === true && reading.state === 'fresh'
            && observedAt != null && now - observedAt < 300 && !reading.fiveHour && week) {
            session = { left: 100, unlimited: true };
        }
        const hasReading = Boolean(session || week);
        const state = hasReading ? (reading.state === 'stale' || failed || now - observedAt >= 300 ? 'stale' : 'fresh')
            : failed ? 'error' : view ? 'unknown' : 'loading';
        item.dataset.state = state;
        marker.hidden = state === 'fresh';
        marker.textContent = ['error', 'stale'].includes(state) ? '!' : '?';
        stale.hidden = state !== 'stale';
        const elapsed = elapsedSince(observedAt, now);
        age.textContent = observedAt == null ? '' : (state === 'stale' ? elapsed : 'Updated ' + elapsed);
        const labels = ['5h Session', 'Weekly'];
        const readings = [session, week];
        const descriptions = readings.map((data, i) => {
            const left = data ? Math.round(data.left * 10) / 10 + '% left' : 'unknown';
            const retained = data?.retainedAt != null ? ' (retained ' + elapsedSince(data.retainedAt, now) + ')' : '';
            return labels[i] + ': ' + left + retained;
        });
        for (const [i, { track, arc }] of rings.entries()) {
            const data = readings[i];
            track.dataset.unknown = String(!data && state !== 'error');
            track.setAttribute('stroke-dasharray', !data && state !== 'error' ? '3 3' : 'none');
            arc.setAttribute('stroke-dasharray', data ? data.left + ' 100' : '0 100');
            arc.style.display = data?.left ? '' : 'none';
        }
        refresh.setAttribute('aria-disabled', String(Boolean(pending)));
        const message = feedback?.control === control ? feedback.text : '';
        if (status.textContent !== message) status.textContent = message;
        details.replaceChildren();
        let summary;
        if (hasReading) {
            const label = [reading.model, reading.effort && reading.effort + ' effort'].filter(Boolean).join(' · ');
            if (label) details.append(element('div', 'ai-usage-notice', label));
            summary = descriptions.join(', ') + (state === 'stale' ? ', stale' : '');
            for (const [i, description] of descriptions.entries()) {
                const data = readings[i];
                const reset = data?.unlimited ? 'no 5h limit' : data?.resetsAt
                    ? 'resets ' + resetFormat.format(data.resetsAt * 1000) : 'reset time unavailable';
                const line = element('div', 'ai-usage-detail');
                line.append(element('strong', '', description), element('span', 'ai-usage-reset', reset));
                details.append(line);
            }
            if (failed) details.append(element('div', 'ai-usage-notice',
                'Last check failed: provider did not return usage data. Showing last known values.'));
        } else {
            summary = state === 'loading' ? 'checking usage' : failed ? 'check failed' : 'usage unknown';
            const message = state === 'loading' ? 'Checking usage…' : failed
                ? "Couldn't check " + names[id] + ' usage: provider did not return usage data.' : 'Usage unknown';
            details.append(element('span', '', message));
        }
        trigger.setAttribute('aria-label', names[id] + ' quota — ' + summary);
    }

    function renderAll() {
        Object.values(controls).forEach(render);
        position();
    }

    const sessionHeaders = { 'X-Session-Token': window.__SESSION_TOKEN__ || '' };
    async function request(url, method = 'GET', headers = sessionHeaders) {
        const response = await fetch(url, { method, headers, cache: 'no-store' });
        if (!response.ok) throw Error('Usage request failed.');
        return response.json();
    }

    let timer;
    function schedule() {
        clearTimeout(timer);
        const now = Date.now() / 1000;
        let next = now + 300;
        for (const id of ids) {
            const reading = view?.providers?.[id];
            if (reading?.state !== 'fresh' || !Number.isFinite(reading.observedAt)) {
                next = Math.min(next, now + 60);
            } else {
                next = Math.min(next, reading.observedAt + 300);
            }
            for (const reset of [reading?.fiveHour?.resetsAt, reading?.weekly?.resetsAt]) {
                if (reset > now) next = Math.min(next, reset + 1);
            }
        }
        timer = setTimeout(() => { if (!document.hidden) void check(); }, next <= now ? 60000 : (next - now) * 1000);
    }

    function check(control) {
        if (pending) return pending;
        const token = window.__SESSION_TOKEN__;
        if (!token) { view ??= {}; renderAll(); return; }
        const announcement = control && { control, text: 'Checking usage…' };
        if (announcement) feedback = announcement;
        pending = (async () => {
            try {
                if (!view) {
                    view = await request('/api/ai-usage');
                    renderAll();
                }
                const headers = control ? { ...sessionHeaders, 'X-Usage-Refresh': 'manual' } : sessionHeaders;
                const result = await request('/api/ai-usage/refresh', 'POST', headers);
                view = await request('/api/ai-usage');
                if (feedback && feedback === announcement) {
                    announcement.text = feedbackText[result.status] || "Couldn't check usage.";
                }
            } catch {
                view ??= {};
                if (feedback && feedback === announcement) announcement.text = "Couldn't check usage.";
            } finally {
                pending = undefined;
                schedule();
                renderAll();
            }
        })();
        renderAll();
        return pending;
    }

    renderAll();
    if (!document.hidden) void check();
    document.addEventListener('visibilitychange', () => { if (!document.hidden) void check(); });
})();
