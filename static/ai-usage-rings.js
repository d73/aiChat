(function () {
    'use strict';

    const row = document.getElementById('ai-usage-rings');
    const orderStatus = document.getElementById('ai-usage-order-status');
    const ids = ['claude', 'codex', 'antigravity'];
    const names = { claude: 'Claude', codex: 'Codex', antigravity: 'Gemini' };
    const orderKey = 'aichat.usageRingOrder.v1';
    const svgNS = 'http://www.w3.org/2000/svg';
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
        const image = element('img', 'ai-usage-logo');
        image.src = '/static/usage-logos/' + names[id] + '.png';
        image.alt = '';
        image.draggable = false;
        return image;
    }

    function ring(gauge, radius, width, style) {
        const attrs = { cx: 32, cy: 32, r: radius, 'stroke-width': width, pathLength: 100, transform: 'rotate(-90 32 32)' };
        const track = svg('circle', { ...attrs, class: 'ai-usage-track' });
        const arc = svg('circle', { ...attrs, class: 'ai-usage-arc ' + style });
        gauge.append(track, arc);
        // Tray dash lengths are multiples of stroke width. Normalize to pathLength 100.
        const unit = width * 100 / (2 * Math.PI * radius);
        return { arc, unknownDash: [0.65 * unit, 1.1 * unit].join(' ') };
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
        const gauge = svg('svg', { class: 'ai-usage-gauge', viewBox: '0 0 64 64', fill: 'none', 'aria-hidden': 'true' });
        const rings = [ring(gauge, 29, 4, 'ai-usage-outer'), ring(gauge, 21.8, 6, 'ai-usage-inner')];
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
        for (const [i, { arc, unknownDash }] of rings.entries()) {
            const data = readings[i];
            arc.dataset.unknown = String(!data);
            arc.setAttribute('stroke-dasharray', data ? data.left + ' 100' : unknownDash);
            arc.style.display = data?.left === 0 ? 'none' : '';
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
