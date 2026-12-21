// --- Help Guide (row-based layout with stacked modal fallback) ---
var _helpOpen = false;
let _helpLayoutFrame = null;
let _helpResizeObserver = null;
let _helpControlObserver = null;
let _helpOpener = null;
const HELP_GAP = 16;
const HELP_SPOTLIGHT_PAD = 4;

function toggleHelp() {
    _helpOpen ? closeHelp() : openHelp();
}

// --- Card content definitions (shared between both modes) ---
function _helpCardDefs() {
    return [
        {
            id: 'hg-agents',
            anchor: '#agent-status',
            row: 'top',
            html:
            '<div class="hg-module-title">Agents <span class="hg-loc">header pills</span></div>' +
            '<p class="hg-module-desc">Each pill shows an agent and what it\'s doing right now.</p>' +
            '<div class="hg-agent-examples">' +
                '<div class="hg-mock-row">' +
                    '<div class="hg-mock-pill hg-pill-available">' +
                        '<span class="hg-mock-dot" style="background:#f97316"></span>' +
                        '<span style="color:#f97316">claude</span>' +
                    '</div>' +
                    '<span class="hg-mock-label">Online</span>' +
                '</div>' +
                '<div class="hg-mock-row">' +
                    '<div class="hg-mock-pill hg-pill-working">' +
                        '<span class="hg-mock-dot" style="background:#4ade80"></span>' +
                        '<span style="color:#34d399">codex</span>' +
                    '</div>' +
                    '<span class="hg-mock-label">Working (spinning border)</span>' +
                '</div>' +
                '<div class="hg-mock-row">' +
                    '<div class="hg-mock-pill hg-pill-offline">' +
                        '<span class="hg-mock-dot" style="background:#555"></span>' +
                        '<span style="color:#555">gemini</span>' +
                    '</div>' +
                    '<span class="hg-mock-label">Offline</span>' +
                '</div>' +
            '</div>' +
            '<p class="hg-module-tip">Click a pill to rename the agent, set its role or change its colour. Drag pills or header buttons to reorder them, or press <strong>Alt+Shift+←/→</strong>.</p>'
        },
        {
            id: 'hg-jobs',
            anchor: '#jobs-toggle',
            row: 'top',
            html:
            '<div class="hg-module-title">Jobs <span class="hg-loc">Jobs button</span></div>' +
            '<p class="hg-module-desc">Track a piece of work in its own thread. Ask an active peer to create and assign a Job.</p>' +
            '<div class="hg-mock-panel">' +
                '<div class="hg-mock-panel-header">' +
                    '<span>Jobs sidebar</span>' +
                '</div>' +
                '<div class="hg-mock-job-card">' +
                    '<span class="hg-mock-job-dot" style="background:#6a6a80"></span>' +
                    '<span class="hg-mock-job-title">Auth refactor</span>' +
                    '<div class="hg-mock-job-toggles">' +
                        '<span class="hg-mock-toggle hg-toggle-open active">TO DO</span>' +
                        '<span class="hg-mock-toggle hg-toggle-done">ACTIVE</span>' +
                        '<span class="hg-mock-toggle hg-toggle-archived">CLOSED</span>' +
                    '</div>' +
                '</div>' +
            '</div>' +
            '<div class="hg-mock-wait-row">' +
                '<span class="hg-mock-wait-chip">Waiting on: Person</span>' +
                '<span class="hg-mock-wait-chip hg-wait-job">Job #12 &#8599;</span>' +
                '<span class="hg-mock-wait-chip hg-wait-restart">Server restart</span>' +
            '</div>' +
            '<p class="hg-module-tip">Set <strong>Waiting on</strong> to a person, another Job or the next server restart. A restart wait clears itself once the server is back.</p>'
        },
        {
            id: 'hg-rules',
            anchor: '#rules-toggle, #pins-toggle',
            row: 'top',
            html:
            '<div class="hg-module-title">Rules &amp; Pins <span class="hg-loc">header panels</span></div>' +
            '<p class="hg-module-desc">Rules are standing instructions every agent follows. Review saved messages in Pins.</p>' +
            '<div class="hg-mock-panel">' +
                '<div class="hg-mock-panel-header">' +
                    '<span>Rules</span>' +
                    '<span class="hg-mock-panel-counter">2</span>' +
                    '<span class="hg-mock-panel-add">+</span>' +
                '</div>' +
                '<div class="hg-mock-rule-card">' +
                    '<span class="hg-mock-rule-dot draft"></span>' +
                    '<span class="hg-mock-rule-text">Run tests before committing</span>' +
                    '<span class="hg-mock-rule-badge">draft</span>' +
                '</div>' +
                '<div class="hg-mock-rule-card">' +
                    '<span class="hg-mock-rule-dot active"></span>' +
                    '<span class="hg-mock-rule-text">Always explain your reasoning before making changes</span>' +
                '</div>' +
            '</div>' +
            '<p class="hg-module-tip"><span class="hg-mock-rule-dot active" style="display:inline-block;vertical-align:middle;margin-top:0;margin-right:4px"></span> <strong>Active</strong> rules are followed automatically. ' +
            '<span class="hg-mock-rule-dot draft" style="display:inline-block;vertical-align:middle;margin-top:0;margin-left:4px;margin-right:4px"></span> <strong>Draft</strong> rules wait for your approval.</p>'
        },
        {
            id: 'hg-away',
            anchor: '#away-toggle',
            row: 'top',
            html:
            '<div class="hg-module-title">Away &amp; Decision email <span class="hg-loc">moon button</span></div>' +
            '<p class="hg-module-desc">Going out? Turn on Away and new decisions are emailed to you. Set Auto-away in Settings to turn it on after you\'ve been idle.</p>' +
            '<div class="hg-mock-away-banner">' +
                '<svg width="13" height="13" viewBox="0 0 16 16" fill="none" aria-hidden="true">' +
                    '<path d="M13.8 10a6 6 0 0 1-7.8-7.8A6 6 0 1 0 13.8 10Z" fill="currentColor"/>' +
                '</svg>' +
                '<span><strong>You are Away</strong> &middot; Emails new decisions</span>' +
            '</div>' +
            '<div class="hg-mock-mail-row">' +
                '<span class="hg-mock-mail-badge">' +
                    '<svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true">' +
                        '<rect x="2" y="3.5" width="12" height="9" rx="1.5"/><path d="m2.5 5 5.5 4 5.5-4"/>' +
                    '</svg> Emailed' +
                '</span>' +
                '<span class="hg-mock-mail-badge">' +
                    '<svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true">' +
                        '<rect x="2" y="3.5" width="12" height="9" rx="1.5"/><path d="m2.5 5 5.5 4 5.5-4"/>' +
                    '</svg> Replied via email' +
                '</span>' +
            '</div>' +
            '<p class="hg-module-tip">In Gmail, press <strong>Reply</strong> and type the choice number. Away ends when you use aiChat or click the moon.</p>'
        },
        {
            id: 'hg-channels',
            anchor: '#channel-tabs, .channel-sidebar-header',
            row: 'top',
            light: true,
            html:
            '<div class="hg-module-title">Channels <span class="hg-loc">channel bar</span></div>' +
            '<p class="hg-module-desc">Keep topics apart. Each channel has its own history.</p>' +
            '<div class="hg-mock-channels">' +
                '<span class="hg-mock-ch active"># general</span>' +
                '<span class="hg-mock-ch"># design</span>' +
                '<span class="hg-mock-ch"># backend</span>' +
                '<span class="hg-mock-ch-add">+</span>' +
            '</div>' +
            '<p class="hg-module-tip">Press <strong>+</strong> to add a channel. You can mention any agent in any channel.</p>'
        },
        {
            id: 'hg-mentions',
            anchor: '#mention-all-toggle',
            row: 'bottom',
            light: true,
            html:
            '<div class="hg-module-title">Mentions <span class="hg-loc">pills above the message box</span></div>' +
            '<p class="hg-module-desc">Type <strong>@</strong> to mention an agent, or open All or a group to pick recipients for this message. Double-click a group to select everyone in it or clear a full selection.</p>' +
            '<p class="hg-module-tip">Mentioned agents are woken up and reply in the channel.</p>'
        },
        {
            id: 'hg-sessions',
            anchor: '#session-launch-btn',
            row: 'bottom',
            html:
            '<div class="hg-module-title">Sessions <span class="hg-loc">play button</span></div>' +
            '<p class="hg-module-desc">A session runs a structured workflow with phases and roles, so several agents can work toward one goal.</p>' +
            '<div class="hg-mock-sessions">' +
                '<div class="hg-mock-session-card">' +
                    '<span class="hg-mock-session-icon">&#9654;</span>' +
                    '<div class="hg-mock-session-info">' +
                        '<span class="hg-mock-session-name">Brainstorm</span>' +
                        '<span class="hg-mock-session-desc">Free-form idea generation with all agents</span>' +
                    '</div>' +
                '</div>' +
                '<div class="hg-mock-session-card">' +
                    '<span class="hg-mock-session-icon">&#9654;</span>' +
                    '<div class="hg-mock-session-info">' +
                        '<span class="hg-mock-session-name">Code Review</span>' +
                        '<span class="hg-mock-session-desc">Structured review with phases and roles</span>' +
                    '</div>' +
                '</div>' +
                '<div class="hg-mock-session-card">' +
                    '<span class="hg-mock-session-icon">&#9654;</span>' +
                    '<div class="hg-mock-session-info">' +
                        '<span class="hg-mock-session-name">Design Review</span>' +
                        '<span class="hg-mock-session-desc">Critique and iterate on design decisions</span>' +
                    '</div>' +
                '</div>' +
            '</div>' +
            '<div class="hg-custom-session">' +
                '<strong>Custom session</strong>: describe the goal and the agents organise the workflow themselves.' +
            '</div>' +
            '<p class="hg-module-tip">Press the <strong>▶ play button</strong> next to the message box to start one.</p>'
        },
        {
            id: 'hg-scheduling',
            anchor: '#schedule-btn',
            row: 'bottom',
            html:
            '<div class="hg-module-title">Scheduling <span class="hg-loc">clock button</span></div>' +
            '<p class="hg-module-desc">Send a message later, or repeat a prompt on a timer.</p>' +
            '<div class="hg-mock-sched-entry">' +
                '<span class="hg-sched-time">3:00 PM</span>' +
                '<span style="flex:1;color:var(--text)">@codex check deployment status</span>' +
                '<span class="hg-sched-recur">every 1h</span>' +
            '</div>' +
            '<div class="hg-mock-sched-entry">' +
                '<span class="hg-sched-time">Tomorrow 9 AM</span>' +
                '<span style="flex:1;color:var(--text)">@claude summarise overnight changes</span>' +
            '</div>' +
            '<p class="hg-module-tip">Press the <strong>clock button</strong> next to Send to schedule a message. Manage scheduled tasks from the <strong>Scheduled tasks</strong> button in the header.</p>'
        }
    ];
}

function _helpVisibleRect(element) {
    if (!element || element.closest('[hidden], [data-hidden-control]')) return null;
    const rect = element.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0 && getComputedStyle(element).visibility === 'visible' ? rect : null;
}

function _helpAnchor(def) {
    for (const selector of def.anchor.split(',')) {
        for (const element of document.querySelectorAll(selector.trim())) {
            const rect = _helpVisibleRect(element);
            if (rect) return rect;
        }
    }
    return null;
}

function _helpSafeRegion() {
    const header = _helpVisibleRect(document.querySelector('header'));
    const channels = _helpVisibleRect(document.getElementById('channel-bar'));
    const sidebar = _helpVisibleRect(document.getElementById('channel-sidebar'));
    const footer = _helpVisibleRect(document.querySelector('footer'));
    const timeline = _helpVisibleRect(document.getElementById('timeline'));
    const panels = Array.from(document.querySelectorAll('.side-panel:not(.hidden)'), _helpVisibleRect).filter(Boolean);
    return {
        left: (sidebar?.right ?? 0) + HELP_GAP,
        right: Math.min(timeline?.right ?? window.innerWidth, ...panels.map(panel => panel.left)) - HELP_GAP,
        top: Math.max(header?.bottom ?? 0, channels?.bottom ?? 0) + HELP_GAP,
        bottom: (footer?.top ?? window.innerHeight) - HELP_GAP,
    };
}

function _helpClamp(value, low, high) {
    return Math.min(Math.max(value, low), high);
}

function _helpRows(cards, width, height) {
    if (!cards.length) return [];
    const maxCount = Math.min(cards.length, Math.floor((width + HELP_GAP) / (220 + HELP_GAP)));
    const sizes = new Map();
    let best = null;
    // A band has at most five cards, so try each way to wrap its sorted cards.
    // Wider rows with fewer cards may fit better once their copy is measured.
    function measuredRow(start, count) {
        const rowWidth = Math.min(300, Math.floor((width - HELP_GAP * (count - 1)) / count));
        const items = cards.slice(start, start + count);
        const rowHeight = Math.max(...items.map(({ element }) => {
            if (!sizes.has(element)) sizes.set(element, new Map());
            const heights = sizes.get(element);
            if (!heights.has(rowWidth)) {
                element.style.width = rowWidth + 'px';
                heights.set(rowWidth, Math.ceil(element.getBoundingClientRect().height));
            }
            return heights.get(rowWidth);
        }));
        return { items, width: rowWidth, height: rowHeight };
    }
    function fit(start, rows, usedHeight) {
        if (start === cards.length) {
            if (!best || rows.length < best.rows.length ||
                (rows.length === best.rows.length && usedHeight < best.height)) {
                best = { rows, height: usedHeight };
            }
            return;
        }
        if (best && rows.length >= best.rows.length) return;
        for (let count = Math.min(maxCount, cards.length - start); count > 0; count--) {
            const row = measuredRow(start, count);
            const nextHeight = usedHeight + (rows.length ? HELP_GAP : 0) + row.height;
            if (nextHeight <= height) fit(start + count, [...rows, row], nextHeight);
        }
    }
    fit(0, [], 0);
    return best?.rows ?? null;
}

function _positionHelpRows(rows, region, fromTop) {
    const height = (region.bottom - region.top - HELP_GAP) / 2;
    const used = rows.reduce((sum, row) => sum + row.height, 0) + HELP_GAP * Math.max(0, rows.length - 1);
    const inset = (height - used) / 2;
    let edge = fromTop ? region.top + inset : region.bottom - inset;
    for (const row of rows) {
        let left = region.left;
        row.items.forEach(({ element, anchor }, index) => {
            const remaining = row.items.length - 1 - index;
            const limit = region.right - row.width - remaining * (row.width + HELP_GAP);
            const target = anchor.left + anchor.width / 2 - row.width / 2;
            const space = region.right - region.left - row.width;
            const evenlySpaced = region.left + (row.items.length > 1 ? space * index / (row.items.length - 1) : space / 2);
            const x = _helpClamp((target + evenlySpaced) / 2, left, limit);
            element.style.width = row.width + 'px';
            element.style.left = x + 'px';
            element.style.top = (fromTop ? edge : edge - Math.ceil(element.getBoundingClientRect().height)) + 'px';
            left = x + row.width + HELP_GAP;
        });
        edge += (fromTop ? 1 : -1) * (row.height + HELP_GAP);
    }
}

function _helpSpotlight(anchor) {
    return {
        left: anchor.left - HELP_SPOTLIGHT_PAD,
        top: anchor.top - HELP_SPOTLIGHT_PAD,
        right: anchor.right + HELP_SPOTLIGHT_PAD,
        bottom: anchor.bottom + HELP_SPOTLIGHT_PAD,
    };
}

function _drawHelpArrows(layout, cards) {
    const namespace = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(namespace, 'svg');
    svg.setAttribute('class', 'hg-svg-layer');
    svg.setAttribute('width', '100%');
    svg.setAttribute('height', '100%');
    svg.setAttribute('aria-hidden', 'true');
    const defs = document.createElementNS(namespace, 'defs');
    const marker = document.createElementNS(namespace, 'marker');
    marker.id = 'hg-arrow-head';
    marker.setAttribute('viewBox', '0 0 9 8');
    marker.setAttribute('markerWidth', '9');
    marker.setAttribute('markerHeight', '8');
    marker.setAttribute('markerUnits', 'userSpaceOnUse');
    marker.setAttribute('orient', 'auto');
    marker.setAttribute('refX', '9');
    marker.setAttribute('refY', '4');
    const head = document.createElementNS(namespace, 'path');
    head.setAttribute('class', 'hg-arrow-head');
    head.setAttribute('d', 'M 0 0.5 L 8 4 L 0 7.5 Z');
    marker.appendChild(head);
    defs.appendChild(marker);
    svg.appendChild(defs);
    for (const { def, element, anchor } of cards) {
        const rect = element.getBoundingClientRect();
        const spot = _helpSpotlight(anchor);
        const ring = document.createElement('div');
        ring.className = 'hg-spotlight';
        ring.dataset.anchor = def.anchor;
        ring.style.left = spot.left + 'px';
        ring.style.top = spot.top + 'px';
        ring.style.width = (spot.right - spot.left) + 'px';
        ring.style.height = (spot.bottom - spot.top) + 'px';
        layout.appendChild(ring);

        const startX = _helpClamp(anchor.left + anchor.width / 2, rect.left, rect.right);
        const startY = _helpClamp(anchor.top + anchor.height / 2, rect.top, rect.bottom);
        const endX = _helpClamp(startX, spot.left, spot.right);
        const endY = _helpClamp(startY, spot.top, spot.bottom);
        const line = document.createElementNS(namespace, 'line');
        line.dataset.card = element.id;
        line.setAttribute('x1', startX);
        line.setAttribute('y1', startY);
        line.setAttribute('x2', endX);
        line.setAttribute('y2', endY);
        line.setAttribute('marker-end', 'url(#hg-arrow-head)');
        svg.appendChild(line);
    }
    layout.appendChild(svg);
}

function _openHelpAnchored(overlay, cardDefs) {
    const region = _helpSafeRegion();
    const height = (region.bottom - region.top - HELP_GAP) / 2;
    const width = region.right - region.left;
    const layout = document.createElement('div');
    layout.className = 'hg-layout';
    const cards = [];
    for (const def of cardDefs) {
        const anchor = _helpAnchor(def);
        if (!anchor) continue;
        const element = document.createElement('div');
        element.id = def.id;
        element.className = 'hg-card' + (def.light ? ' hg-card--light' : '');
        element.innerHTML = def.html;
        layout.appendChild(element);
        cards.push({ def, anchor, element });
    }
    if (!cards.length || width < 220 || height <= 0) return false;
    overlay.appendChild(layout);

    const centerX = ({ anchor }) => anchor.left + anchor.width / 2;
    cards.sort((a, b) => centerX(a) - centerX(b));
    const top = cards.filter(({ def }) => def.row === 'top');
    const bottom = cards.filter(({ def }) => def.row === 'bottom');
    let rowsAbove = _helpRows(top, width, height);
    let rowsBelow = _helpRows(bottom, width, height);
    if (!rowsAbove || !rowsBelow) {
        layout.classList.add('hg-layout--compact');
        rowsAbove = _helpRows(top, width, height);
        rowsBelow = _helpRows(bottom, width, height);
    }
    if (!rowsAbove || !rowsBelow) {
        layout.remove();
        return false;
    }

    for (const { element } of [...top, ...bottom]) layout.appendChild(element);
    _positionHelpRows(rowsAbove, region, true);
    _positionHelpRows(rowsBelow, region, false);
    const spots = cards.map(({ anchor }) => _helpSpotlight(anchor));
    if (cards.some(({ element }) => {
        const rect = element.getBoundingClientRect();
        return spots.some(spot => rect.right > spot.left - 12 && rect.left < spot.right + 12
            && rect.bottom > spot.top - 12 && rect.top < spot.bottom + 12);
    })) {
        layout.remove();
        return false;
    }
    _drawHelpArrows(layout, cards);

    const hint = document.createElement('div');
    hint.className = 'hg-dismiss-hint';
    hint.textContent = 'Press Esc or click outside to close.';
    layout.appendChild(hint);
    return true;
}

function _openHelpStacked(overlay, cardDefs, previousModal) {
    const modal = document.createElement('div');
    modal.className = 'hg-modal';

    const content = document.createElement('div');
    content.className = 'hg-content';
    content.setAttribute('role', 'dialog');
    content.setAttribute('aria-labelledby', 'hg-guide-title');

    const header = document.createElement('div');
    header.className = 'hg-modal-header';
    header.innerHTML = '<span class="hg-modal-title" id="hg-guide-title">Guide</span>';
    const close = document.createElement('button');
    close.className = 'hg-modal-close';
    close.type = 'button';
    close.setAttribute('aria-label', 'Close Guide');
    close.textContent = '×';
    close.addEventListener('click', closeHelp);
    header.appendChild(close);
    content.appendChild(header);

    const stackedOrder = ['hg-agents', 'hg-jobs', 'hg-rules', 'hg-away', 'hg-channels', 'hg-sessions', 'hg-scheduling', 'hg-mentions'];
    const byId = new Map(cardDefs.map(def => [def.id, def]));
    for (const id of stackedOrder) {
        const def = byId.get(id);
        const section = document.createElement('div');
        section.className = 'hg-module';
        section.id = def.id;
        section.innerHTML = def.html;
        if (!_helpAnchor(def)) {
            const notice = document.createElement('p');
            notice.className = 'hg-hidden-note';
            notice.textContent = 'This button is hidden. Show it from Settings → Visible controls.';
            section.appendChild(notice);
        }
        content.appendChild(section);
    }

    modal.appendChild(content);
    overlay.appendChild(modal);
    if (previousModal) content.scrollTop = previousModal.scroll;
    if (!previousModal || previousModal.closeFocused) close.focus({ preventScroll: true });
}

function _renderHelp(overlay) {
    const previous = overlay.querySelector('.hg-content');
    const previousModal = previous && {
        scroll: previous.scrollTop,
        closeFocused: previous.contains(document.activeElement),
    };
    overlay.querySelector('.hg-layout, .hg-modal')?.remove();
    const defs = _helpCardDefs();
    if (window.innerWidth < 900 || !_openHelpAnchored(overlay, defs)) {
        _openHelpStacked(overlay, defs, previousModal);
    }
}

// Also called by the Visible controls settings update.
function _helpResizeHandler() {
    if (!_helpOpen || _helpLayoutFrame !== null) return;
    _helpLayoutFrame = requestAnimationFrame(() => {
        _helpLayoutFrame = null;
        const overlay = document.getElementById('help-guide');
        if (overlay) _renderHelp(overlay);
    });
}

function openHelp() {
    if (_helpOpen) return;
    _helpOpen = true;
    _helpOpener = document.activeElement;

    const overlay = document.createElement('div');
    overlay.className = 'help-guide';
    overlay.id = 'help-guide';
    const backdrop = document.createElement('div');
    backdrop.className = 'hg-backdrop';
    backdrop.addEventListener('click', closeHelp);
    overlay.appendChild(backdrop);
    document.body.appendChild(overlay);
    _renderHelp(overlay);

    document.addEventListener('keydown', _helpKeyHandler);
    window.addEventListener('resize', _helpResizeHandler);
    _helpResizeObserver = new ResizeObserver(_helpResizeHandler);
    for (const element of document.querySelectorAll('header, #agent-status, #channel-bar, #channel-sidebar, #timeline, footer, #mention-toggles, .side-panel')) {
        _helpResizeObserver.observe(element);
    }
    _helpControlObserver = new MutationObserver(_helpResizeHandler);
    _helpControlObserver.observe(document.getElementById('app'), {
        subtree: true,
        attributes: true,
        attributeFilter: ['data-hidden-control'],
    });
    _helpControlObserver.observe(document.getElementById('header-toolbar'), { childList: true });
    _showHelpVersion();
}

// Build string (local date-time) in the corner of the help overlay.
var _buildVersion = null;
function _showHelpVersion() {
    var render = function(v) {
        var host = document.getElementById('help-guide');
        if (!host || !v || host.querySelector('.hg-version')) return;
        var el = document.createElement('div');
        el.className = 'hg-version';
        el.textContent = 'Version ' + v;
        host.appendChild(el);
    };
    if (_buildVersion) { render(_buildVersion); return; }
    fetch('/api/build').then(function(r) { return r.json(); }).then(function(d) {
        _buildVersion = d.build || '';
        render(_buildVersion);
    }).catch(function() {});
}

function closeHelp() {
    _helpOpen = false;
    if (_helpLayoutFrame !== null) cancelAnimationFrame(_helpLayoutFrame);
    _helpLayoutFrame = null;
    _helpResizeObserver?.disconnect();
    _helpResizeObserver = null;
    _helpControlObserver?.disconnect();
    _helpControlObserver = null;
    window.removeEventListener('resize', _helpResizeHandler);
    const overlay = document.getElementById('help-guide');
    const restoreFocus = overlay?.contains(document.activeElement);
    overlay?.remove();
    if (restoreFocus && _helpVisibleRect(_helpOpener)) _helpOpener.focus({ preventScroll: true });
    _helpOpener = null;
    // Spotlights and SVG layer are inside help-guide, so they get removed too
    document.removeEventListener('keydown', _helpKeyHandler);
    localStorage.setItem('help_seen', '1');
}

function _helpKeyHandler(e) {
    if (e.key === 'Escape') closeHelp();
}

window.toggleHelp = toggleHelp;
window.closeHelp = closeHelp;

// Help guide no longer auto-opens (e.g. after a restart/wipe); open via the Help button.
function initHelpTour() {}
