/* Status and mention pills share one server-backed display order. */
'use strict';

window.createPresenceUi = function createPresenceUi({
    readAgents, colorOverride, escapeHtml, showPillPopover, saveAppearanceSettings, playAttentionSound, updateRole,
    onOrderChange = () => {},
}) {
    let agentPillOrder = [];
    let savedPillNames = new Map();
    const workflowPillKeys = new Map();
    const labelOrder = new Intl.Collator(undefined, { sensitivity: 'base', numeric: true });
    const labelTie = new Intl.Collator(undefined, { caseFirst: 'lower', numeric: true });

    function enableDragScroll(el, ignoreSelector) {
        let isDown = false, startX, scrollLeft;
        el.addEventListener('mousedown', e => {
            if (e.button !== 0 || (ignoreSelector && e.target.closest(ignoreSelector))) return;
            isDown = true; startX = e.pageX - el.offsetLeft; scrollLeft = el.scrollLeft;
            el.style.cursor = 'grabbing';
        });
        el.addEventListener('mouseleave', () => { isDown = false; el.style.cursor = ''; });
        el.addEventListener('mouseup', () => { isDown = false; el.style.cursor = ''; });
        el.addEventListener('mousemove', e => {
            if (!isDown) return;
            e.preventDefault();
            el.scrollLeft = scrollLeft - (e.pageX - el.offsetLeft - startX);
        });
    }

    function setup() {
        const mentionRow = document.getElementById('mention-toggles');
        enableDragScroll(mentionRow, '[data-reorderable]');
        const statusRow = document.getElementById('agent-status');
        enableDragScroll(statusRow, '[data-reorderable]');
        setupHorizontalReorder(statusRow, {
            move: (item, anchor, after) => movePill(statusPillKey(item), statusPillKey(anchor), after),
            status: document.getElementById('agent-pill-order-status'),
            label: item => item.querySelector('.status-label').textContent,
        });
        setupHorizontalReorder(mentionRow, {
            move: (item, anchor, after) => moveAgentPill(item.dataset.agent, anchor.dataset.agent, after),
            status: document.getElementById('agent-pill-order-status'),
            label: item => item.textContent,
        });
    }

    function pillKey(name) {
        return workflowPillKeys.get(name) || readAgents()[name]?.identity_id;
    }

    function canonicalPillOrder() {
        const agentConfig = readAgents();
        const currentKeys = new Map();
        for (const [name, cfg] of Object.entries(agentConfig)) {
            if (cfg.identity_id) currentKeys.set(cfg.identity_id, pillKey(name));
        }
        const exactSlots = new Set(agentPillOrder);
        return [...new Set(agentPillOrder.map(key => {
            if (currentKeys.has(key)) return currentKeys.get(key);
            const name = savedPillNames.get(key);
            if (!name) return key;
            const currentId = agentConfig[name]?.identity_id;
            // Historical hints only fill in for a replacement without its own saved slot.
            if (currentId && exactSlots.has(currentId)) return key;
            return pillKey(name) ?? key;
        }))];
    }

    function orderedAgentEntries() {
        const positions = new Map(canonicalPillOrder().map((identity, index) => [identity, index]));
        return Object.entries(readAgents()).sort(([a, left], [b, right]) => {
            const leftPosition = positions.get(pillKey(a)) ?? agentPillOrder.length;
            const rightPosition = positions.get(pillKey(b)) ?? agentPillOrder.length;
            const leftLabel = left.label || a;
            const rightLabel = right.label || b;
            return leftPosition - rightPosition || labelOrder.compare(leftLabel, rightLabel)
                || labelTie.compare(leftLabel, rightLabel) || labelTie.compare(a, b);
        });
    }

    // Fill only the agent slots, keeping special options and unknown values in place.
    function orderAgentChoices(choices, nameFor) {
        const ranks = new Map(orderedAgentEntries().map(([name], index) => [name, index]));
        const agents = choices.filter(choice => ranks.has(nameFor(choice)))
            .sort((left, right) => ranks.get(nameFor(left)) - ranks.get(nameFor(right)));
        let index = 0;
        return choices.map(choice => ranks.has(nameFor(choice)) ? agents[index++] : choice);
    }

    function reorderAgentChildren(container, nameFor) {
        const focused = document.activeElement;
        const ordered = orderAgentChoices([...container.children], nameFor);
        reorderPillRow(container, ordered, container.firstElementChild);
        if (container.contains(focused) && document.activeElement !== focused) focused.focus({ preventScroll: true });
    }

    function applyOrder(order, names = savedPillNames) {
        if (order.length === agentPillOrder.length && order.every((id, index) =>
            id === agentPillOrder[index] && names.get(id) === savedPillNames.get(id))) return;
        agentPillOrder = order;
        savedPillNames = names;
        syncPillRows();
        onOrderChange();
    }

    function statusPillKey(pill) {
        return pill.dataset.workflowOrderKey || pillKey(pill.dataset.agent);
    }

    function syncPillRows() {
        const entries = orderedAgentEntries();
        const focused = document.activeElement;
        const mentions = document.getElementById('mention-toggles');
        const individualPills = [...mentions.querySelectorAll('.mention-toggle')];
        const mentionPills = new Map(individualPills.map(pill => [pill.dataset.agent, pill]));
        reorderPillRow(mentions, entries.map(([name]) => mentionPills.get(name)).filter(Boolean),
            individualPills[0] || null);

        const status = document.getElementById('agent-status');
        const positions = new Map(canonicalPillOrder().map((key, index) => [key, index]));
        const agents = new Map(entries.map(([name], index) => [name, index]));
        const score = pill => positions.get(statusPillKey(pill)) ??
            positions.size + (agents.get(pill.dataset.agent) ?? agents.size);
        reorderPillRow(status, [...status.children].sort((a, b) => score(a) - score(b)), status.firstElementChild);
        if (focused && document.activeElement !== focused) focused.focus({ preventScroll: true });
    }

    function reorderPillRow(row, pills, next) {
        const scroll = row.scrollLeft;
        for (const pill of pills) {
            if (pill !== next) row.insertBefore(pill, next);
            next = pill.nextElementSibling;
        }
        row.scrollLeft = scroll;
    }

    function moveAgentPill(name, anchorName, after) {
        return movePill(pillKey(name), pillKey(anchorName), after);
    }

    function movePill(identity, anchor, after) {
        if (!identity || !anchor || identity === anchor) return false;
        // Include saved identities that are currently absent, plus any new agents in label order.
        const status = document.getElementById('agent-status');
        const order = [...new Set([
            ...canonicalPillOrder(), ...orderedAgentEntries().map(([name]) => pillKey(name)),
            ...[...status.children].map(statusPillKey),
        ].filter(Boolean))];
        order.splice(order.indexOf(identity), 1);
        order.splice(order.indexOf(anchor) + Number(after), 0, identity);
        applyOrder(order);
        saveAppearanceSettings({ agent_pill_order: order });
        return true;
    }

    function createStatusPill(name, cfg = {}) {
        const pill = document.createElement('div');
        pill.className = 'status-pill';
        pill.style.setProperty('--agent-color', colorOverride(name) || cfg.color || '#4ade80');
        pill.innerHTML = `<span class="status-dot"></span><span class="status-label">${escapeHtml(cfg.label || name)}</span>`;
        return pill;
    }

    function registerWorkflowStatusPill(pill, pluginId, identity) {
        const key = `plugin:${pluginId}`;
        workflowPillKeys.set(identity, key);
        pill.dataset.workflowOrderKey = key;
        pill.dataset.reorderable = '';
        pill.tabIndex = 0;
        syncPillRows();
        onOrderChange();
    }

    async function reviewRequest(name) {
        const panel = document.createElement('dialog');
        panel.style.cssText = 'max-width:min(38rem,90vw);max-height:80vh;border-radius:12px;padding:20px;overflow:auto';
        const heading = document.createElement('h3');
        heading.textContent = '@' + name + ' · Request';
        const detail = document.createElement('pre');
        detail.style.cssText = 'white-space:pre-wrap;overflow-wrap:anywhere;max-height:42vh;overflow:auto';
        detail.textContent = 'Checking request…';
        const close = document.createElement('button');
        close.textContent = 'Close';
        close.onclick = () => panel.close();
        panel.append(heading, detail, close);
        panel.addEventListener('close', () => panel.remove());
        document.body.appendChild(panel);
        panel.showModal();
        async function call(body) {
            const response = await fetch('/api/managed/' + encodeURIComponent(name) + '/request', {
                method: 'POST', cache: 'no-store', headers: {
                    'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN,
                }, body: JSON.stringify(body),
            });
            if (!response.ok) throw new Error();
            return response.json();
        }
        try {
            const item = await call({});
            heading.textContent = '@' + name + (item.kind === 'input' ? ' · Question' : ' · Permission request');
            detail.textContent = item.detail;
            const actions = document.createElement('div');
            const text = document.createElement('textarea');
            if (item.kind === 'input') {
                text.setAttribute('aria-label', 'Answer');
                text.maxLength = 4096;
                actions.appendChild(text);
            }
            for (const choice of item.kind === 'input' ? ['Answer'] : item.choices) {
                const button = document.createElement('button');
                button.textContent = choice;
                button.onclick = async () => {
                    const answer = item.kind === 'input' ? text.value : choice;
                    if (!answer.trim()) return;
                    actions.remove();
                    try {
                        await call({ item, answer });
                        detail.textContent = 'Reply queued. Check the pane if the request stays open.';
                    } catch {
                        detail.textContent = 'Reply unconfirmed. Check the current request in TermGrid.';
                    }
                };
                actions.appendChild(button);
            }
            close.before(actions);
        } catch {
            detail.textContent = 'No current request for this browser. Check the TermGrid pane.';
        }
    }

    function render() {
        const container = document.getElementById('agent-status');
        container.innerHTML = '';
        for (const [name, cfg] of orderedAgentEntries()) {
            const pill = createStatusPill(name, cfg);
            if (cfg.state === 'pending') pill.classList.add('pending');
            pill.id = `status-${name}`;
            pill.dataset.agent = name;
            pill.setAttribute('role', 'button');
            pill.tabIndex = 0;
            const reorderable = Boolean(pillKey(name));
            if (reorderable) pill.dataset.reorderable = '';
            pill.dataset.baseTitle = reorderable ? `@${name} · Drag to reorder` : '';
            pill.dataset.hint = pill.dataset.baseTitle;
            const unknown = document.createElement('span');
            unknown.className = 'status-unknown';
            unknown.textContent = 'ⓘ';
            unknown.dataset.hint = 'Activity unknown · screen unavailable';
            unknown.setAttribute('role', 'img');
            unknown.setAttribute('aria-label', unknown.dataset.hint);
            unknown.hidden = true;
            pill.appendChild(unknown);
            // Left-click to toggle pill popover (rename + role + color)
            pill.addEventListener('click', (e) => {
                e.stopPropagation();
                if (pill.dataset.managedRequest === 'true') {
                    reviewRequest(name);
                    return;
                }
                // Toggle: close if this pill's popover is already open
                const existing = document.querySelector(`.pill-popover[data-agent="${name}"]`);
                if (existing) { existing.remove(); return; }
                const mode = cfg.state === 'pending' ? 'pending' : 'rename';
                showPillPopover(pill, {
                    name, label: cfg.label || name, color: cfg.color || '#888',
                    base: cfg.base || '', mode,
                });
            });
            pill.addEventListener('keydown', event => {
                if (pill.dataset.workflowOrderKey || !['Enter', ' '].includes(event.key)) return;
                event.preventDefault();
                if (!event.repeat) pill.click();
            });
            container.appendChild(pill);
        }
    }

    function updateStatus(data) {
        for (const [name, info] of Object.entries(data)) {
            if (name === 'paused') continue;
            const pill = document.getElementById(`status-${name}`);
            if (!pill) continue;

            pill.classList.remove('available', 'working', 'offline', 'quota-paused');
            const quota = info.quota_pause;
            const runtime = info.available ? info.managed_status : null;
            const needsReview = ['Blocked on You', 'Waiting for approval'].includes(runtime);
            pill.dataset.managedRequest = String(!quota && needsReview);
            pill.classList.toggle('quota-paused', Boolean(quota));
            pill.dataset.hint = pill.dataset.baseTitle;
            let accessibleLabel = null;
            const label = pill.querySelector('.status-quota-retry');
            if (label) label.remove();
            let detail = pill.querySelector('.pill-detail');
            if (quota || !runtime || ['Idle', 'Working', 'Working · running command'].includes(runtime)) {
                detail?.remove();
            } else {
                if (!detail) {
                    detail = document.createElement('span');
                    detail.className = 'pill-detail';
                    pill.appendChild(detail);
                }
                const text = runtime.replace(/^Working · /, '');
                if (detail.textContent !== text) detail.textContent = text;
            }
            if (quota) {
                const reason = { quota: 'usage limit', spend_limit: 'monthly spend limit',
                    both: 'usage limit and monthly spend limit' }[quota.reason];
                const retry = quota.retry_at ? new Date(quota.retry_at).toLocaleTimeString([], {
                    hour: 'numeric', minute: '2-digit',
                }).replace(/\s/g, '').toLowerCase() : '';
                const retryLabel = document.createElement('span');
                retryLabel.className = 'status-quota-retry';
                retryLabel.textContent = retry || 'Quota paused';
                pill.appendChild(retryLabel);
                pill.dataset.hint = `Quota paused${retry ? ` · retries ~${retry}` : ''} (${reason})`;
                accessibleLabel = `${info.label || name} · Quota paused${reason ? ` (${reason})` : ''}`;
            } else if (runtime) {
                pill.dataset.hint = runtime + (needsReview ? ' · Review request' : '');
                accessibleLabel = `${info.label || name} · ${pill.dataset.hint}`;
            }
            if (accessibleLabel !== pill.getAttribute('aria-label')) {
                if (accessibleLabel === null) pill.removeAttribute('aria-label');
                else pill.setAttribute('aria-label', accessibleLabel);
            }
            const wasNeedsInput = pill.classList.contains('needs-input');
            const needsInput = !quota && (pill.dataset.workflowAttention === undefined
                ? !!(info.needs_input && info.available) : pill.dataset.workflowAttention === 'true');
            const unknown = !quota && info.available && info.activity_known === false;
            const unknownIcon = pill.querySelector('.status-unknown');
            if (unknownIcon) unknownIcon.hidden = !unknown;
            pill.classList.toggle('needs-input', needsInput);
            // Sound once when a pill starts needing you (not on every status refresh, not during history replay).
            if (needsInput && !wasNeedsInput) playAttentionSound(name);
            // Pending pills keep their pending animation (set when the pill is rendered)
            if (!quota && !pill.classList.contains('pending')) {
                if (info.busy && info.available && !unknown) {
                    pill.classList.add('working');
                } else if (info.available) {
                    pill.classList.add('available');
                } else {
                    pill.classList.add('offline');
                }
            }

            // Keep agent color in sync
            if (info.color) pill.style.setProperty('--agent-color', colorOverride(name) || info.color);

            // Track role (displayed on bubbles, not on pill)
            if (info.role !== undefined) updateRole(name, info.role);
        }
    }

    return { setup, render, updateStatus, applyOrder, orderedAgentEntries, orderAgentChoices, reorderAgentChildren,
        createStatusPill, registerWorkflowStatusPill };
};
