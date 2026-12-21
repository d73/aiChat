// channels.js -- Channel tabs, switching, filtering, CRUD
// Extracted from chat.js PR 4.  Reads shared state via window.* bridges.

'use strict';

// ---------------------------------------------------------------------------
// State (local to channels)
// ---------------------------------------------------------------------------

const _channelScrollMsg = Object.create(null);  // channel name -> message ID at top of viewport

const builtInChannels = ['general', 'system'];

// Built-ins are fixed before the sorted ordinary channels.
function sortedChannelList() {
    const ordinary = window.channelList.filter(name => !builtInChannels.includes(name));
    ordinary.sort((a, b) => a.toLowerCase().localeCompare(b.toLowerCase()) || a.localeCompare(b));
    return ['general', ...(window.channelList.includes('system') ? ['system'] : []), ...ordinary];
}

// ---------------------------------------------------------------------------
// Groups: active / inactive (idle for N hours) / archived (manual)
// ---------------------------------------------------------------------------

const GROUPS_OPEN_KEY = 'aichat-channel-groups-open';
const _ARCHIVE_ICON = '<svg width="12" height="12" viewBox="0 0 16 16" fill="none"><path d="M2 3.5h12v3H2zM3 6.5V13h10V6.5M6.5 9h3" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg>';
const _RESTORE_ICON = '<svg width="12" height="12" viewBox="0 0 16 16" fill="none"><path d="M2 3.5h12v3H2zM3 6.5V13h10V6.5M8 11.5V8.5M6.5 10L8 8.5 9.5 10" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg>';

let _channelActivity = Object.create(null);   // channel -> newest message time (epoch seconds)
let _archivedChannels = [];
let _inactiveHours = 24;     // 0 = never mark channels inactive
let _groupSignature = '';

// "general" is always active. Archived wins over inactive. A channel with no
// messages yet counts as active so a brand-new channel doesn't vanish.
function channelGroup(name) {
    if (builtInChannels.includes(name)) return 'active';
    if (_archivedChannels.includes(name)) return 'archived';
    const last = _channelActivity[name];
    if (_inactiveHours > 0 && last && Date.now() / 1000 - last > _inactiveHours * 3600) return 'inactive';
    return 'active';
}

function _groupedChannels() {
    const groups = { active: [], inactive: [], archived: [] };
    for (const name of sortedChannelList()) groups[channelGroup(name)].push(name);
    return groups;
}

function _computeGroupSignature() {
    const g = _groupedChannels();
    return `${g.active.join(',')}|${g.inactive.join(',')}|${g.archived.join(',')}`;
}

// Called by chat.js whenever a settings payload arrives.
function setChannelPrefs(prefs) {
    refreshChannelWorkFolders();
    if (Array.isArray(prefs.archived)) _archivedChannels = prefs.archived;
    if (Number.isFinite(prefs.inactiveHours)) _inactiveHours = prefs.inactiveHours;
    if (prefs.activity && typeof prefs.activity === 'object') _channelActivity = Object.assign(Object.create(null), prefs.activity);
}

// Called for each message; a new message pulls an idle channel back to active.
function noteChannelActivity(channel, timestamp) {
    if (!Number.isFinite(timestamp) || timestamp <= (_channelActivity[channel] || 0)) return;
    _channelActivity[channel] = timestamp;
    if (_groupSignature && _computeGroupSignature() !== _groupSignature) renderChannelTabs();
}

function _openGroups() {
    try { return JSON.parse(localStorage.getItem(GROUPS_OPEN_KEY)) || {}; } catch { return {}; }
}

function _toggleGroup(group) {
    const open = _openGroups();
    open[group] = !open[group];
    try { localStorage.setItem(GROUPS_OPEN_KEY, JSON.stringify(open)); } catch { /* optional */ }
    renderChannelSidebar();
}

function _sendArchive(name, archived) {
    if (builtInChannels.includes(name)) return;
    window.ws.send(JSON.stringify({ type: 'channel_archive', name, archived }));
    if (archived && window.activeChannel === name) switchChannel('general');
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function _getTopVisibleMsgId() {
    const scroll = document.getElementById('timeline');
    const container = document.getElementById('messages');
    if (!scroll || !container) return null;
    const rect = scroll.getBoundingClientRect();
    for (const el of container.children) {
        const id = el.dataset.id || el.dataset.systemFirstId;
        if (el.hidden || el.style.display === 'none' || !id) continue;
        const elRect = el.getBoundingClientRect();
        if (elRect.bottom > rect.top) return id;
    }
    return null;
}

// ---------------------------------------------------------------------------
// Render
// ---------------------------------------------------------------------------

function channelClearButton(name) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'ch-clear-btn';
    button.dataset.hint = 'Clear Chat';
    button.setAttribute('aria-label', 'Clear Chat');
    button.innerHTML = '<svg width="12" height="12" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M2 9l7-7 5 5-7 7H5l-3-3zM5 6l5 5M7 14h7" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>';
    button.onclick = event => {
        event.stopPropagation();
        clearChat(name);
    };
    return button;
}

function renderChannelTabs() {
    const container = document.getElementById('channel-tabs');
    if (!container) return;

    cancelFolderClicks(container);
    // Preserve inline create input if it exists
    hideChannelName();
    const existingCreate = container.querySelector('.channel-inline-create');
    const focusedEditorControl = existingCreate?.contains(document.activeElement) ? document.activeElement : null;
    const scrollLeft = container.scrollLeft;
    container.innerHTML = '';

    _groupSignature = _computeGroupSignature();
    for (const name of sortedChannelList()) {
        const group = channelGroup(name);
        const tab = document.createElement('button');
        tab.className = 'channel-tab' + (name === window.activeChannel ? ' active' : '')
            + (group !== 'active' ? ' dimmed' : '');
        tab.dataset.channel = name;
        if (name === window.activeChannel) tab.setAttribute('aria-current', 'true');
        if (group !== 'active') tab.dataset.hint = group === 'archived' ? 'Archived' : 'Inactive';
        const needsYou = window.ChannelAttention ? window.ChannelAttention.reason(name) : '';
        if (needsYou) { tab.classList.add('needs-you'); tab.dataset.hint = needsYou; }

        const label = document.createElement('span');
        label.className = 'channel-tab-label';
        label.textContent = '# ' + name;
        tab.appendChild(label);
        showFullChannelNameOnInteraction(tab, label, name);
        if (name === 'system') window.SystemChannel?.channelLabel(tab, label);

        const unread = window.channelUnread[name] || 0;
        if (unread > 0 && name !== window.activeChannel) {
            const dot = document.createElement('span');
            dot.className = 'channel-unread-dot';
            dot.textContent = unread > 99 ? '99+' : unread;
            tab.appendChild(dot);
        }

        // Channel actions (visible in edit mode).
        if (!builtInChannels.includes(name)) {
            const actions = document.createElement('span');
            actions.className = 'channel-tab-actions';

            const editBtn = document.createElement('button');
            editBtn.className = 'ch-edit-btn';
            editBtn.dataset.hint = 'Rename';
            editBtn.setAttribute('aria-label', editBtn.dataset.hint);
            editBtn.innerHTML = '<svg width="12" height="12" viewBox="0 0 16 16" fill="none"><path d="M11.5 2.5l2 2L5 13H3v-2L11.5 2.5z" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/></svg>';
            editBtn.onclick = (e) => { e.stopPropagation(); showChannelRenameDialog(name); };
            actions.appendChild(editBtn);
            actions.appendChild(channelClearButton(name));

            const archiveBtn = document.createElement('button');
            archiveBtn.className = 'ch-archive-btn';
            archiveBtn.dataset.hint = group === 'archived' ? 'Restore' : 'Archive';
            archiveBtn.setAttribute('aria-label', archiveBtn.dataset.hint);
            archiveBtn.innerHTML = group === 'archived' ? _RESTORE_ICON : _ARCHIVE_ICON;
            archiveBtn.onclick = (e) => { e.stopPropagation(); _sendArchive(name, group !== 'archived'); };
            actions.appendChild(archiveBtn);

            const delBtn = document.createElement('button');
            delBtn.className = 'ch-delete-btn';
            delBtn.dataset.hint = 'Delete';
            delBtn.setAttribute('aria-label', delBtn.dataset.hint);
            delBtn.innerHTML = '<svg width="12" height="12" viewBox="0 0 16 16" fill="none"><path d="M3 4h10M6 4V3h4v1M5 4v8.5h6V4" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg>';
            delBtn.onclick = (e) => { e.stopPropagation(); deleteChannel(name); };
            actions.appendChild(delBtn);

            tab.appendChild(actions);
        } else if (name === 'general') {
            const actions = document.createElement('span');
            actions.className = 'channel-tab-actions';
            actions.appendChild(channelClearButton(name));
            tab.appendChild(actions);
        }
        if (name !== 'system') addChannelWorkFolderControl(name, tab, 'channel-tabs');

        tab.onclick = (e) => {
            if (e.target.closest('.channel-tab-actions')) return;
            if (name === window.activeChannel) {
                // Second click on active tab -- toggle edit controls
                if (name !== 'system') tab.classList.toggle('editing');
            } else {
                // Clear any editing state, switch channel
                document.querySelectorAll('.channel-tab.editing').forEach(t => t.classList.remove('editing'));
                switchChannel(name);
            }
        };

        container.appendChild(tab);
        if (name === 'system') appendSystemDivider(container);
    }

    // Re-append inline create if it was open
    if (existingCreate) {
        restoreChannelEditor(container, existingCreate);
    }

    container.scrollLeft = scrollLeft;
    focusedEditorControl?.focus({ preventScroll: true });
    renderChannelSidebar();
    syncChannelWorkFolderAnchor();
}

// ---------------------------------------------------------------------------
// Sidebar (Discord/Slack-style vertical list)
// ---------------------------------------------------------------------------

function renderChannelSidebar() {
    const list = document.getElementById('channel-sidebar-list');
    if (!list) return;

    cancelFolderClicks(list);
    // Preserve inline create/rename if present
    hideChannelName();
    const existingCreate = list.querySelector('.channel-inline-create');
    const focusedEditorControl = existingCreate?.contains(document.activeElement) ? document.activeElement : null;
    list.innerHTML = '';

    _groupSignature = _computeGroupSignature();
    const groups = _groupedChannels();
    for (const name of groups.active) {
        list.appendChild(_buildSidebarRow(name, 'active'));
        if (name === 'system') appendSystemDivider(list);
    }

    // Inactive and Archived are collapsible groups, closed by default. A group
    // holding the channel you're viewing stays open so it never disappears.
    const open = _openGroups();
    for (const [group, title] of [['archived', 'Archived'], ['inactive', 'Inactive']]) {
        const names = groups[group];
        if (!names.length) continue;
        const expanded = !!open[group] || names.includes(window.activeChannel);

        const header = document.createElement('button');
        header.className = 'channel-group-header';
        header.setAttribute('aria-expanded', String(expanded));
        header.innerHTML = '<span class="channel-group-chevron" aria-hidden="true">&#9656;</span>';
        const text = document.createElement('span');
        text.textContent = title;
        header.appendChild(text);
        const count = document.createElement('span');
        count.className = 'channel-group-count';
        count.textContent = String(names.length);
        header.appendChild(count);
        header.onclick = () => _toggleGroup(group);
        list.appendChild(header);

        if (expanded) for (const name of names) list.appendChild(_buildSidebarRow(name, group));
    }

    renderSidebarJobs();
    if (existingCreate) restoreChannelEditor(list, existingCreate);
    focusedEditorControl?.focus({ preventScroll: true });
}

const expandedClosedJobs = new Set();
const sidebarJobSignatures = new WeakMap();

// Status messages are complete snapshots. Update names in place to preserve keyboard focus.
let sidebarAgents = new Map();

function paintSidebarAgent(item) {
    const name = item.dataset.jobAgent;
    const color = sidebarAgents.get(name);
    item.classList.toggle('unavailable', !color);
    item.style.color = color ? window.agentColorOverride?.(name) || color : '';
}

function updateSidebarAgents(status) {
    sidebarAgents = new Map();
    for (const [name, info] of Object.entries(status)) {
        if (info?.available && !info.quota_pause) {
            sidebarAgents.set(name.toLowerCase(), info.color || getColor(name));
        }
    }
    document.querySelectorAll('.sidebar-job-people [data-job-agent]').forEach(paintSidebarAgent);
}

Hub.on('status', event => updateSidebarAgents(event.data));

function sidebarJobRow(job) {
    const row = document.createElement('div');
    row.className = 'sidebar-job';
    const open = document.createElement('button');
    open.type = 'button';
    open.className = 'sidebar-job-open';
    open.classList.toggle('needs-you', job.reasons.length > 0);
    open.dataset.jobId = job.id;
    if (job.selected) open.setAttribute('aria-current', 'true');
    const status = {open: 'To Do', done: 'Active', archived: 'Closed'}[job.status];
    const label = '#' + job.id + ' ' + job.title;
    open.setAttribute('aria-label', [label, status, ...job.reasons, job.unread && job.unread + ' unread'].filter(Boolean).join(', '));
    const dot = document.createElement('span');
    dot.className = 'job-status-dot ' + job.status;
    const text = document.createElement('span');
    text.className = 'sidebar-job-title';
    text.textContent = label;
    open.append(dot, text);
    if (job.reasons.length || job.unread) {
        const badge = document.createElement('span');
        badge.className = 'sidebar-job-badge';
        badge.textContent = [job.reasons.length ? '!' : '', job.unread || ''].join('');
        open.append(badge);
    }
    if (job.status !== 'archived' && (job.assignee || job.waiting_on)) {
        const people = document.createElement('span');
        people.className = 'sidebar-job-people';
        const person = (name, operator) => {
            const item = document.createElement('span');
            item.textContent = name;
            if (operator) item.className = 'sidebar-job-operator';
            else if (name) {
                if (name.toLowerCase() === window.username?.toLowerCase()) item.style.color = getColor(name);
                else {
                    item.dataset.jobAgent = name.toLowerCase();
                    paintSidebarAgent(item);
                }
            }
            return item;
        };
        people.append(person(job.assignee, false));
        if (job.waiting_on) {
            const arrow = document.createElement('span');
            arrow.textContent = '→';
            people.append(arrow, person(job.waiting_on,
                job.waiting_on.toLowerCase() === window.username?.toLowerCase()));
        }
        const info = [job.assignee && 'Assigned: ' + job.assignee,
            job.waiting_on && 'Waiting on: ' + job.waiting_on].filter(Boolean).join(' · ');
        open.setAttribute('aria-label', open.getAttribute('aria-label') + ', ' + info);
        open.dataset.hint = label + ' · ' + info;
        open.classList.add('has-people');
        open.append(people);
    }
    open.onclick = () => {
        if (window.activeChannel !== job.channel) switchChannel(job.channel);
        window.Jobs.openSidebarJob(job.id);
    };
    row.append(open);
    if (job.status === 'archived' && window.SESSION_TOKEN) {
        const remove = document.createElement('button');
        remove.type = 'button';
        remove.className = 'job-trash-btn';
        remove.dataset.deleteId = job.id;
        remove.setAttribute('aria-label', 'Delete job #' + job.id);
        remove.dataset.hint = remove.getAttribute('aria-label');
        remove.textContent = '×';
        remove.onclick = () => window.deleteJobPermanent(job.id);
        row.append(remove);
    }
    return row;
}

function renderSidebarJobs() {
    const list = document.getElementById('channel-sidebar-list');
    if (!list || !window.Jobs?.sidebarItems) return;
    const items = window.Jobs.sidebarItems();
    const groups = new Map();
    for (const job of items) {
        if (!groups.has(job.channel)) groups.set(job.channel, []);
        groups.get(job.channel).push(job);
    }
    for (const channel of list.querySelectorAll('.channel-sidebar-row[data-channel]')) {
        const name = channel.dataset.channel;
        const jobs = groups.get(name) || [];
        const old = channel.nextElementSibling?.matches('.sidebar-jobs') ? channel.nextElementSibling : null;
        if (!jobs.length) {
            old?.remove();
            continue;
        }
        const expanded = expandedClosedJobs.has(name);
        const signature = JSON.stringify([expanded, window.username, jobs, jobs.map(job =>
            [job.assignee && getColor(job.assignee), job.waiting_on && getColor(job.waiting_on)])]);
        if (old && sidebarJobSignatures.get(old) === signature) continue;
        const group = document.createElement('div');
        group.className = 'sidebar-jobs';
        sidebarJobSignatures.set(group, signature);
        group.setAttribute('role', 'group');
        group.setAttribute('aria-label', 'Jobs in #' + name);
        const closed = [];
        for (const job of jobs) {
            if (job.status === 'archived') closed.push(job);
            else group.append(sidebarJobRow(job));
        }
        if (closed.length) {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'sidebar-jobs-closed';
            button.textContent = 'Closed (' + closed.length + ')';
            button.setAttribute('aria-expanded', String(expanded));
            button.onclick = () => {
                if (expanded) expandedClosedJobs.delete(name);
                else expandedClosedJobs.add(name);
                renderSidebarJobs();
            };
            group.append(button);
            if (expanded) for (const job of closed) group.append(sidebarJobRow(job));
        }
        const focused = old?.contains(document.activeElement) ? document.activeElement : null;
        if (old) old.replaceWith(group);
        else channel.after(group);
        if (focused) {
            const replacement = [...group.querySelectorAll('button')].find(button =>
                button.dataset.jobId === focused.dataset.jobId && button.dataset.deleteId === focused.dataset.deleteId);
            (replacement || group.querySelector('.sidebar-jobs-closed') || channel).focus({preventScroll: true});
        }
    }
}

function appendSystemDivider(container) {
    const divider = document.createElement('span');
    divider.className = 'system-channel-divider';
    divider.setAttribute('aria-hidden', 'true');
    container.appendChild(divider);
}

function _buildSidebarRow(name, group) {
    const row = document.createElement('button');
    row.className = 'channel-sidebar-row' + (name === window.activeChannel ? ' active' : '')
        + (group !== 'active' ? ' dimmed' : '');
    row.dataset.channel = name;
    if (name === window.activeChannel) row.setAttribute('aria-current', 'true');
    const needsYou = window.ChannelAttention ? window.ChannelAttention.reason(name) : '';
    if (needsYou) { row.classList.add('needs-you'); row.dataset.hint = needsYou; }

    const label = document.createElement('span');
    label.className = 'channel-sidebar-row-label';
    label.textContent = '# ' + name;
    row.appendChild(label);
    showFullChannelNameOnInteraction(row, label, name);

    const unread = window.channelUnread[name] || 0;
    if (unread > 0 && name !== window.activeChannel) {
        const dot = document.createElement('span');
        dot.className = 'channel-sidebar-row-unread';
        dot.textContent = unread > 99 ? '99+' : unread;
        row.appendChild(dot);
    }
    if (name === 'system') window.SystemChannel?.channelLabel(row, label);

    if (!builtInChannels.includes(name)) {
        const actions = document.createElement('span');
        actions.className = 'channel-sidebar-row-actions';

        const editBtn = document.createElement('button');
        editBtn.dataset.hint = 'Rename';
        editBtn.setAttribute('aria-label', editBtn.dataset.hint);
        editBtn.innerHTML = '<svg width="12" height="12" viewBox="0 0 16 16" fill="none"><path d="M11.5 2.5l2 2L5 13H3v-2L11.5 2.5z" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/></svg>';
        editBtn.onclick = (e) => { e.stopPropagation(); _showSidebarRenameDialog(name); };
        actions.appendChild(editBtn);
        actions.appendChild(channelClearButton(name));

        const archiveBtn = document.createElement('button');
        archiveBtn.dataset.hint = group === 'archived' ? 'Restore' : 'Archive';
        archiveBtn.setAttribute('aria-label', archiveBtn.dataset.hint);
        archiveBtn.innerHTML = group === 'archived' ? _RESTORE_ICON : _ARCHIVE_ICON;
        archiveBtn.onclick = (e) => { e.stopPropagation(); _sendArchive(name, group !== 'archived'); };
        actions.appendChild(archiveBtn);

        const delBtn = document.createElement('button');
        delBtn.dataset.hint = 'Delete';
        delBtn.setAttribute('aria-label', delBtn.dataset.hint);
        delBtn.innerHTML = '<svg width="12" height="12" viewBox="0 0 16 16" fill="none"><path d="M3 4h10M6 4V3h4v1M5 4v8.5h6V4" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg>';
        delBtn.onclick = (e) => { e.stopPropagation(); _sidebarConfirmDelete(name, row, label); };
        actions.appendChild(delBtn);

        row.appendChild(actions);
    } else if (name === 'general') {
        const actions = document.createElement('span');
        actions.className = 'channel-sidebar-row-actions';
        actions.appendChild(channelClearButton(name));
        row.appendChild(actions);
    }
    if (name !== 'system') addChannelWorkFolderControl(name, row, 'channel-sidebar-list');

    row.onclick = (e) => {
        if (e.target.closest('.channel-sidebar-row-actions')) return;
        switchChannel(name);
    };

    return row;
}

function _showSidebarRenameDialog(oldName) {
    const list = document.getElementById('channel-sidebar-list');
    if (list) showInlineChannelRename(list, oldName);
}

function _sidebarConfirmDelete(name, row, label) {
    if (builtInChannels.includes(name) || row.classList.contains('confirm-delete')) return;
    const actions = row.querySelector('.channel-sidebar-row-actions');
    const originalText = label.textContent;
    const originalOnclick = row.onclick;

    row.classList.add('confirm-delete');
    label.textContent = `delete #${name}?`;
    if (actions) actions.style.display = 'none';

    const confirmBar = document.createElement('span');
    confirmBar.className = 'channel-sidebar-row-actions';
    confirmBar.style.display = 'flex';

    const tickBtn = document.createElement('button');
    tickBtn.dataset.hint = 'Confirm delete';
    tickBtn.setAttribute('aria-label', tickBtn.dataset.hint);
    tickBtn.innerHTML = '<svg width="12" height="12" viewBox="0 0 16 16" fill="none"><path d="M3 8.5l3.5 3.5 6.5-7" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>';

    const crossBtn = document.createElement('button');
    crossBtn.dataset.hint = 'Cancel';
    crossBtn.setAttribute('aria-label', crossBtn.dataset.hint);
    crossBtn.innerHTML = '<svg width="12" height="12" viewBox="0 0 16 16" fill="none"><path d="M4 4l8 8M12 4l-8 8" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>';

    confirmBar.appendChild(tickBtn);
    confirmBar.appendChild(crossBtn);
    row.appendChild(confirmBar);

    const revert = () => {
        row.classList.remove('confirm-delete');
        label.textContent = originalText;
        if (actions) actions.style.display = '';
        confirmBar.remove();
        row.onclick = originalOnclick;
        document.removeEventListener('click', outsideClick);
    };

    tickBtn.onclick = (e) => {
        e.stopPropagation();
        revert();
        window.ws.send(JSON.stringify({ type: 'channel_delete', name }));
        if (window.activeChannel === name) switchChannel('general');
    };
    crossBtn.onclick = (e) => { e.stopPropagation(); revert(); };
    row.onclick = (e) => { e.stopPropagation(); };

    const outsideClick = (e) => { if (!row.contains(e.target)) revert(); };
    setTimeout(() => document.addEventListener('click', outsideClick), 0);
}

// ---------------------------------------------------------------------------
// Switch / filter
// ---------------------------------------------------------------------------

function switchChannel(name) {
    window.Jobs?.closeMainJob?.();
    if (name === window.activeChannel) return;
    cancelFolderClicks();
    const focusedList = document.activeElement?.closest('#channel-tabs, #channel-sidebar-list');
    const prevChannel = window.activeChannel;
    // Save top-visible message ID for current channel
    const topId = _getTopVisibleMsgId();
    if (topId) _channelScrollMsg[window.activeChannel] = topId;
    window._setActiveChannel(name);
    // Swap the sticky @-mention toggles to this channel's remembered set
    if (window._onChannelSwitchMentions) window._onChannelSwitchMentions(prevChannel, name);
    window.channelUnread[name] = 0;
    if (window.ChannelAttention) window.ChannelAttention.clear(name);
    localStorage.setItem('aichat-channel', name);
    filterMessagesByChannel();
    renderChannelTabs();
    if (focusedList) findChannelEntry(focusedList, name)?.focus({ preventScroll: true });
    if (typeof updateEarlierHistoryControl === 'function') updateEarlierHistoryControl();
    Store.set('activeChannel', name);
    document.querySelector('#channel-tabs .channel-tab.active')?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    // Restore: scroll to saved message, or bottom if none saved
    const savedId = _channelScrollMsg[name];
    if (savedId) {
        const el = document.querySelector(`.message[data-id="${savedId}"]`);
        const row = el && window.SystemChannel.visibleRow(el);
        if (row && !row.hidden && !row.closest('.system-registration-group')?.hidden) {
            row.scrollIntoView({ block: 'start' });
            if (typeof dayFloatRefresh === 'function') dayFloatRefresh();
            return;
        }
    }
    window.scrollToBottom();
    if (typeof dayFloatRefresh === 'function') dayFloatRefresh();
}

function filterMessagesByChannel() {
    const container = document.getElementById('messages');
    if (!container) return;

    for (const el of container.children) {
        const ch = el.dataset.channel || 'general';
        el.style.display = ch === window.activeChannel ? '' : 'none';
    }
    if (window.activeChannel === 'system') window.SystemChannel?.applyFilter();
}

// ---------------------------------------------------------------------------
// Create
// ---------------------------------------------------------------------------

let channelNameTooltip = null;
let channelNameAnchor = null;
let closeChannelEditor = null;

function placeChannelPopover(popover, anchor) {
    const rect = anchor.getBoundingClientRect();
    const margin = 8;
    const left = Math.min(rect.left, window.innerWidth - popover.offsetWidth - margin);
    const below = rect.bottom + 4;
    const above = rect.top - popover.offsetHeight - 4;
    popover.style.left = `${Math.max(margin, left)}px`;
    popover.style.top = `${below + popover.offsetHeight <= window.innerHeight - margin
        ? below : Math.max(margin, above)}px`;
}


const CHANNEL_FOLDER_API = '/api/channel-work-folders';
const CHANNEL_FOLDER_ICON = '<svg aria-hidden="true" width="14" height="14" viewBox="0 0 16 16" fill="none"><path d="M2 4h4l1.5 2H14v7H2z" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/></svg>';
let channelWorkFolders = new Map();
let workFolderRefresh = null;
let workFolderEditor = null;
let folderDoubleClickMs = 500;
const pendingFolderClicks = new Map();
const openingFolders = new Set();

function cancelFolderClick(button) {
    clearTimeout(pendingFolderClicks.get(button));
    pendingFolderClicks.delete(button);
}

function cancelFolderClicks(container = document) {
    for (const button of pendingFolderClicks.keys()) {
        if (container.contains(button)) cancelFolderClick(button);
    }
}

function setFolderControlState(button, folder) {
    if (!button) return;
    const path = folder?.path;
    button.hidden = !folder;
    button.classList.toggle('linked', Boolean(path || folder?.has_instructions));
    button.dataset.hint = path ? path + '\nClick to edit · Double-click to open in Explorer' : 'Local work folder';
    if (folder?.paths?.length > 1 || folder?.has_instructions) {
        const labels = [...folder.paths];
        if (folder.has_instructions) labels.push('Channel instructions.md');
        if (path) labels.push('Double-click to open the first folder');
        button.dataset.hint = labels.join('\n');
        button.setAttribute('aria-label', labels.join(', '));
    } else button.setAttribute('aria-label', path ? 'Local work folder — ' + path : button.dataset.hint);
}

function addChannelWorkFolderControl(name, entry, containerId) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'channel-folder-button';
    button.setAttribute('aria-haspopup', 'dialog');
    button.setAttribute('aria-expanded', 'false');
    button.innerHTML = CHANNEL_FOLDER_ICON;
    button.onclick = (event) => {
        event.stopPropagation();
        const folder = channelWorkFolders.get(name);
        if (!folder?.path || event.detail === 0) {
            openChannelWorkFolder(name, button, containerId);
        } else if (event.detail === 1) {
            cancelFolderClick(button);
            pendingFolderClicks.set(button, setTimeout(() => {
                pendingFolderClicks.delete(button);
                openChannelWorkFolder(name, button, containerId);
            }, folderDoubleClickMs));
        }
    };
    button.ondblclick = (event) => {
        event.stopPropagation();
        cancelFolderClick(button);
        if (channelWorkFolders.get(name)?.path) openLinkedFolder(name, containerId);
    };
    entry.prepend(button);
    setFolderControlState(button, channelWorkFolders.get(name));
}

async function openLinkedFolder(name, containerId, index = 0) {
    const folder = channelWorkFolders.get(name);
    if (!folder?.path || openingFolders.has(name)) return;
    openingFolders.add(name);
    const activeChannel = window.activeChannel;
    let error;
    try {
        const response = await fetch(CHANNEL_FOLDER_API + '/open', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.__SESSION_TOKEN__ || '' },
            body: JSON.stringify({ channel: name, revision: folder.revision, ...(index ? { index } : {}) }),
        });
        if (response.ok) return;
        if (response.status === 409 || response.status === 403) {
            await refreshChannelWorkFolders();
            return;
        }
        ({ error } = await response.json());
    } catch {
        error = 'Could not open the local work folder in Explorer.';
    } finally {
        openingFolders.delete(name);
    }
    if (error && workFolderEditor?.name === name) {
        workFolderEditor.openError(error);
        return;
    }
    if (!error || activeChannel !== window.activeChannel || workFolderEditor
        || channelWorkFolders.get(name)?.revision !== folder.revision) return;
    const container = document.getElementById(containerId);
    const row = container && findChannelEntry(container, name);
    const button = row?.querySelector('.channel-folder-button');
    if (button && !button.hidden) openChannelWorkFolder(name, button, containerId, error);
}

async function refreshChannelWorkFolders() {
    workFolderRefresh?.abort();
    const controller = new AbortController();
    workFolderRefresh = controller;
    let channels = {};
    let doubleClickMs;
    try {
        const response = await fetch(CHANNEL_FOLDER_API, {
            headers: { 'X-Session-Token': window.__SESSION_TOKEN__ || '' },
            signal: controller.signal,
        });
        if (response.ok) ({ channels, double_click_ms: doubleClickMs } = await response.json());
        else if (response.status !== 403 && response.status !== 404) return;
    } catch {
        return;
    }
    if (controller.signal.aborted) return;
    folderDoubleClickMs = Number.isInteger(doubleClickMs) && doubleClickMs > 0 ? doubleClickMs : 500;
    const previous = channelWorkFolders;
    channelWorkFolders = new Map(Object.entries(channels || {}));
    document.querySelectorAll('#channel-tabs .channel-tab, #channel-sidebar-list .channel-sidebar-row')
        .forEach(row => {
            const button = row.querySelector('.channel-folder-button');
            const folder = channelWorkFolders.get(row.dataset.channel);
            const oldFolder = previous.get(row.dataset.channel);
            if (folder?.revision !== oldFolder?.revision || folder?.path !== oldFolder?.path) {
                cancelFolderClick(button);
            }
            setFolderControlState(button, folder);
        });
    const editor = workFolderEditor;
    const current = editor && channelWorkFolders.get(editor.name);
    if (editor && (!current || (!editor.saving && current.revision !== editor.revision))) editor.close();
}

function syncChannelWorkFolderAnchor() {
    const editor = workFolderEditor;
    if (!editor || editor.anchor.isConnected) return;

    const container = document.getElementById(editor.containerId);
    const row = container && findChannelEntry(container, editor.name);
    const replacement = row?.querySelector('.channel-folder-button');
    if (!replacement || replacement.hidden) {
        editor.close();
        return;
    }
    editor.anchor = replacement;
    replacement.setAttribute('aria-expanded', 'true');
    editor.position();
}

function openChannelWorkFolder(name, trigger, containerId, error) {
    const folder = channelWorkFolders.get(name);
    if (!folder || !trigger.isConnected) return;
    cancelFolderClicks();
    workFolderEditor?.close();
    closeChannelEditor?.();
    hideChannelName();
    trigger.setAttribute('aria-expanded', 'true');

    const form = document.createElement('form');
    form.className = 'channel-popover channel-folder-popover';
    form.setAttribute('role', 'dialog');
    form.setAttribute('aria-labelledby', 'channel-work-folder-heading');

    const header = document.createElement('div');
    header.className = 'channel-folder-header';
    const heading = document.createElement('strong');
    heading.id = 'channel-work-folder-heading';
    heading.textContent = '#' + name;

    const dismiss = document.createElement('button');
    dismiss.type = 'button';
    dismiss.textContent = '×';
    dismiss.dataset.hint = 'Close';
    dismiss.setAttribute('aria-label', dismiss.dataset.hint);
    header.append(heading, dismiss);

    const label = document.createElement('label');
    label.htmlFor = 'channel-work-folder';
    label.textContent = 'Linked folders';
    const input = document.createElement('input');
    input.id = label.htmlFor;
    input.setAttribute('aria-label', 'Local work folder');
    input.type = 'text';
    input.spellcheck = false;
    input.autocomplete = 'off';
    input.placeholder = 'Leave empty to unlink';
    const field = document.createElement('div');
    field.className = 'channel-folder-field';
    const browse = document.createElement('button');
    browse.type = 'button';
    browse.className = 'channel-folder-browse';
    browse.dataset.hint = 'Choose folder in File Explorer';
    browse.setAttribute('aria-label', browse.dataset.hint);
    browse.innerHTML = '<svg width="17" height="17" viewBox="0 0 18 18" fill="none" aria-hidden="true"><path d="M4 10V2h12v14H8M2 16l8-8M5.5 8H10v4.5" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>';
    field.append(input, browse);
    input.value = folder.path || '';
    input.setAttribute('aria-describedby', 'channel-work-folder-status');

    const footer = document.createElement('div');
    footer.className = 'channel-folder-footer';
    const feedback = document.createElement('div');
    feedback.id = 'channel-work-folder-status';
    const save = document.createElement('button');
    save.type = 'submit';
    save.className = 'channel-folder-save';
    save.dataset.hint = folder.paths ? 'Save channel settings' : 'Save local work folder';
    save.setAttribute('aria-label', save.dataset.hint);
    save.textContent = '✓';
    const paths = folder.paths || (folder.path ? [folder.path] : []);
    const rows = document.createElement('div');
    rows.className = 'channel-directory-list';
    const add = action('+', () => appendRow('').focus());
    add.className = 'channel-folder-add';
    add.dataset.hint = 'Add folder';
    add.setAttribute('aria-label', add.dataset.hint);
    footer.append(feedback, add, save);
    const instructions = document.createElement('details');
    instructions.className = 'channel-instructions';
    instructions.open = Boolean(folder.has_instructions);
    const summary = document.createElement('summary');
    summary.textContent = 'Channel instructions.md';
    const markdown = document.createElement('textarea');
    markdown.setAttribute('aria-label', 'Channel instructions in Markdown');
    markdown.placeholder = 'What should agents know when working in this channel?';
    markdown.rows = 6;
    const note = document.createElement('small');
    note.textContent = 'Shared with agents in this channel. Clear the text and save to remove the file.';
    instructions.append(summary, markdown, note);
    const help = document.createElement('small');
    help.textContent = 'The first folder is the default. Remove links without deleting files.';
    form.append(header, label, rows, help, instructions, footer);
    let loading = Boolean(folder.has_instructions);
    let loadFailed = false;

    function action(text, fn) {
        const button = document.createElement('button');
        button.type = 'button';
        button.textContent = text;
        button.onclick = fn;
        return button;
    }

    function appendRow(value, index = -1) {
        const row = document.createElement('div');
        row.className = 'channel-directory';
        const fieldNode = index === 0 ? field : field.cloneNode(true);
        const path = fieldNode.querySelector('input');
        const picker = fieldNode.querySelector('button');
        path.defaultValue = path.value = value;
        if (index !== 0) {
            path.removeAttribute('id');
            path.removeAttribute('aria-invalid');
            path.setAttribute('aria-label', 'Additional folder');
            path.placeholder = 'Enter a local directory';
            path.oninput = validateInput;
        }
        picker.onclick = () => pick(path);
        const remove = action('×', () => {
            if (index === 0) input.value = '';
            else row.remove();
            validateInput();
        });
        remove.setAttribute('aria-label', 'Remove folder link');
        const open = action('Open', () => openLinkedFolder(name, containerId, index));
        open.hidden = !value;
        row.append(fieldNode, open, remove);
        rows.append(row);
        if (index === -1) {
            validateInput();
            editor.position();
        }
        return path;
    }
    appendRow(paths[0] || '', 0);
    paths.slice(1).forEach((path, index) => appendRow(path, index + 1));
    document.body.appendChild(form);

    let timer;
    let request;
    const editor = {
        name, anchor: trigger, containerId, revision: folder.revision, saving: false,
        position: () => placeChannelPopover(form, editor.anchor),
        openError: message => report(message, 'invalid'),
        close: () => {
            clearTimeout(timer);
            request?.abort();
            form.remove();
            window.removeEventListener('resize', editor.position);
            document.removeEventListener('scroll', editor.position, true);
            document.removeEventListener('click', outside, true);
            document.removeEventListener('keydown', escape, true);
            workFolderEditor = null;
            editor.anchor.setAttribute('aria-expanded', 'false');
            if (editor.anchor.isConnected) editor.anchor.focus({ preventScroll: true });
        },
    };
    workFolderEditor = editor;

    function outside(event) {
        if (!form.contains(event.target) && !editor.anchor.contains(event.target)) editor.close();
    }

    function escape(event) {
        if (event.key !== 'Escape') return;
        event.preventDefault();
        event.stopPropagation();
        editor.close();
    }

    function report(text, state) {
        if (loadFailed) {
            text = 'Could not load instructions. Reopen channel settings.';
            state = 'invalid';
        }
        feedback.dataset.state = state;
        feedback.setAttribute('role', state === 'invalid' ? 'alert' : 'status');
        feedback.textContent = text;
        save.disabled = loading || loadFailed || !['empty', 'valid'].includes(state);
        const picking = state === 'picking';
        rows.inert = add.disabled = picking || editor.saving;
        markdown.disabled = loading || loadFailed || editor.saving;
        for (const row of rows.children) {
            const path = row.querySelector('input');
            const open = row.children[1];
            open.hidden = !path.value || path.value !== path.defaultValue;
        }
        if (state === 'invalid') input.setAttribute('aria-invalid', 'true');
        else input.removeAttribute('aria-invalid');
        editor.position();
    }

    async function submitFolder(saving) {
        const controller = new AbortController();
        request = controller;
        editor.saving = saving;
        const restoreSelection = saving && document.activeElement === input;
        const selection = [input.selectionStart, input.selectionEnd];
        report(saving ? 'Saving…' : 'Checking…', 'pending');
        input.disabled = saving;
        let data;
        try {
            const values = Array.from(rows.querySelectorAll('input'), el => el.value).filter(Boolean);
            const extended = saving && (Array.isArray(folder.paths) || values.length > 1 || markdown.value);
            const payload = extended ? { paths: values, instructions: markdown.value }
                : { path: saving ? values[0] || '' : input.value };
            const response = await fetch(CHANNEL_FOLDER_API + (saving ? (extended ? '/context' : '') : '/validate'), {
                method: saving ? 'PUT' : 'POST',
                headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.__SESSION_TOKEN__ || '' },
                body: JSON.stringify({ channel: name, ...payload, revision: editor.revision }),
                signal: controller.signal,
            });
            data = await response.json();
            if (response.ok && (data.channel !== name || data.revision !== editor.revision)) {
                data = { error: 'Channel changed. Reopen the local work folder.' };
            }
        } catch {
            data = { error: saving ? 'Could not save the local work folder.' : 'Could not check the local work folder.' };
        }
        if (workFolderEditor !== editor || controller.signal.aborted || request !== controller) return;
        request = null;
        editor.saving = false;
        input.disabled = false;
        if (restoreSelection && document.activeElement === document.body) {
            input.focus({ preventScroll: true });
            input.setSelectionRange(...selection);
        }
        if (data.error) report(data.error, 'invalid');
        else if (saving) {
            editor.close();
            refreshChannelWorkFolders();
        } else if (data.status === 'git') {
            const suffix = data.branch ? ' (' + data.branch + ')' : data.detached ? ' (detached HEAD)' : '';
            report('✓ Git repo' + suffix, 'valid');
        } else if (data.status === 'local') report('✓ Local folder', 'valid');
        else report('Leave empty and save to unlink.', 'empty');
    }

    function validateInput() {
        clearTimeout(timer);
        request?.abort();
        request = null;
        if (input.value === '') {
            const hasLinks = Array.from(rows.querySelectorAll('input')).some(el => el.value);
            report(hasLinks ? 'Folders will be checked when you save.' : 'Leave empty and save to unlink.', 'empty');
        } else {
            report('Checking…', 'pending');
            timer = setTimeout(() => submitFolder(false), 180);
        }
    }

    dismiss.onclick = editor.close;
    form.addEventListener('submit', (event) => {
        event.preventDefault();
        if (!save.disabled) submitFolder(true);
    });
    async function pick(target) {
        clearTimeout(timer);
        request?.abort();
        const controller = new AbortController();
        request = controller;
        report('Choosing folder…', 'picking');
        try {
            const response = await fetch(CHANNEL_FOLDER_API + '/pick', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.__SESSION_TOKEN__ || '' },
                body: JSON.stringify({ channel: name, revision: editor.revision }),
                signal: controller.signal,
            });
            const data = await response.json();
            if (workFolderEditor !== editor || request !== controller) return;
            if (!response.ok) {
                report(data.error || 'Could not choose a folder.', 'invalid');
                return;
            }
            if (data.path) target.value = data.path;
            validateInput();
            target.focus();
            target.select();
        } catch {
            if (!controller.signal.aborted) report('Could not choose a folder.', 'invalid');
        }
    };
    input.addEventListener('input', validateInput);
    instructions.ontoggle = editor.position;
    markdown.oninput = () => {
        if (feedback.dataset.state === 'invalid' && !loadFailed) validateInput();
    };
    if (loading) {
        const query = new URLSearchParams({ channel: name, revision: editor.revision });
        fetch(CHANNEL_FOLDER_API + '/instructions?' + query, {
            headers: { 'X-Session-Token': window.__SESSION_TOKEN__ || '' },
        }).then(async response => {
            if (!response.ok) throw new Error();
            const data = await response.json();
            if (typeof data.instructions !== 'string') throw new Error();
            if (workFolderEditor !== editor) return;
            markdown.value = data.instructions;
            loading = markdown.disabled = false;
            save.disabled = !['empty', 'valid'].includes(feedback.dataset.state);
        }).catch(() => {
            if (workFolderEditor !== editor) return;
            loadFailed = true;
            report('Could not load instructions. Reopen channel settings.', 'invalid');
        });
    }
    window.addEventListener('resize', editor.position);
    document.addEventListener('scroll', editor.position, true);
    document.addEventListener('click', outside, true);
    document.addEventListener('keydown', escape, true);
    if (error) report(error, 'invalid');
    else validateInput();
    input.focus();
    input.select();
}

function hideChannelName() {
    channelNameTooltip?.remove();
    channelNameTooltip = null;
    channelNameAnchor = null;
}

function showFullChannelNameOnInteraction(item, label, name) {
    item.setAttribute('aria-label', label.textContent);
    window.Hints.register(item, () => {
        if (channelNameAnchor === item || label.scrollWidth <= label.clientWidth || item.matches('.confirm-delete')) return;
        hideChannelName();
        channelNameAnchor = item;
        channelNameTooltip = document.createElement('div');
        channelNameTooltip.className = 'channel-popover channel-name-tooltip';
        channelNameTooltip.setAttribute('aria-hidden', 'true');
        channelNameTooltip.textContent = '# ' + name;
        document.body.appendChild(channelNameTooltip);
        placeChannelPopover(channelNameTooltip, item);
        return { node: channelNameTooltip, hide: hideChannelName };
    });
}

function findChannelEntry(container, name) {
    return [...container.querySelectorAll('.channel-tab, .channel-sidebar-row')]
        .find(entry => entry.dataset.channel === name);
}

function restoreChannelEditor(container, wrapper) {
    const target = findChannelEntry(container, wrapper.dataset.renameChannel);
    if (!target) {
        container.appendChild(wrapper);
        return;
    }
    target.hidden = true;
    target.insertAdjacentElement('afterend', wrapper);
}

function validateChannelInput(value, oldName) {
    const name = value.replace(/^ +| +$/g, '');
    if (!name) return 'Enter a channel name.';
    if (name.includes('/') || name.includes('\\')) return 'Slashes aren’t allowed in channel names.';
    if (name.length > 100) return `Channel names can be at most 100 characters (${name.length} entered).`;
    if (/[^A-Za-z0-9._-]/.test(name)) return 'Use only ASCII letters, digits, periods, hyphens, and underscores.';
    const canonical = name.toLowerCase();
    if (canonical === '.' || canonical === '..' || builtInChannels.includes(canonical)) {
        return 'This channel name is reserved.';
    }
    if (canonical.endsWith('.git') || canonical.endsWith('.wiki')) return 'Channel names can’t end in .git or .wiki.';
    if (canonical !== oldName && window.channelList.some(channel => channel.toLowerCase() === canonical)) {
        return 'A channel with this name already exists.';
    }
    return '';
}

function showChannelCreateDialog() {
    const inSidebar = document.body.classList.contains('channels-in-sidebar');
    const container = document.getElementById(inSidebar ? 'channel-sidebar-list' : 'channel-tabs');
    const addButton = document.getElementById(inSidebar ? 'channel-sidebar-add' : 'channel-add-btn');
    openChannelEditor(container, addButton);
}

function showChannelRenameDialog(oldName) {
    showInlineChannelRename(document.getElementById('channel-tabs'), oldName);
}

function showInlineChannelRename(container, oldName) {
    if (builtInChannels.includes(oldName)) return;
    const target = findChannelEntry(container, oldName);
    if (target) openChannelEditor(container, target, oldName);
}

function openChannelEditor(container, trigger, oldName) {
    cancelFolderClicks();
    closeChannelEditor?.();
    workFolderEditor?.close();
    hideChannelName();

    const wrapper = document.createElement('form');
    wrapper.className = 'channel-inline-create';
    if (oldName) wrapper.dataset.renameChannel = oldName;

    const prefix = document.createElement('span');
    prefix.className = 'channel-input-prefix';
    prefix.textContent = '#';
    prefix.setAttribute('aria-hidden', 'true');

    const input = document.createElement('input');
    input.type = 'text';
    input.setAttribute('aria-label', 'Channel name');
    input.placeholder = 'Channel name';
    input.value = oldName || '';

    const confirm = document.createElement('button');
    confirm.type = 'submit';
    confirm.className = 'confirm-btn';
    confirm.textContent = '✓';
    confirm.dataset.hint = oldName ? 'Rename' : 'Create';
    confirm.setAttribute('aria-label', confirm.dataset.hint);

    const cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.className = 'cancel-btn';
    cancel.textContent = '✕';
    cancel.dataset.hint = 'Cancel';
    cancel.setAttribute('aria-label', cancel.dataset.hint);

    const count = document.createElement('span');
    count.className = 'channel-input-count';
    count.hidden = true;
    count.id = 'channel-input-count';

    const error = document.createElement('div');
    error.className = 'channel-popover channel-input-error';
    error.id = 'channel-input-error';
    error.setAttribute('role', 'alert');
    error.hidden = true;

    const updateFeedback = (message = '') => {
        const length = input.value.replace(/^ +| +$/g, '').length;
        count.textContent = `${length}/100`;
        count.hidden = length < 80;
        if (!count.hidden) wrapper.scrollIntoView({ block: 'nearest', inline: 'nearest' });
        const descriptions = [];
        if (message) descriptions.push(error.id);
        if (!count.hidden) descriptions.push(count.id);
        if (descriptions.length) input.setAttribute('aria-describedby', descriptions.join(' '));
        else input.removeAttribute('aria-describedby');
        if (message) input.setAttribute('aria-invalid', 'true');
        else input.removeAttribute('aria-invalid');
        error.hidden = !message;
        if (error.textContent !== message) error.textContent = message;
        repositionError();
    };

    const repositionError = () => {
        if (!error.hidden) placeChannelPopover(error, input);
    };

    closeChannelEditor = () => {
        wrapper.remove();
        error.remove();
        window.removeEventListener('resize', repositionError);
        document.removeEventListener('scroll', repositionError, true);
        const focusTarget = oldName ? findChannelEntry(container, oldName) : trigger;
        if (focusTarget) {
            focusTarget.hidden = false;
            focusTarget.focus();
        }
        closeChannelEditor = null;
    };

    cancel.onclick = () => closeChannelEditor();
    wrapper.addEventListener('keydown', (event) => {
        if (event.key !== 'Escape') return;
        event.preventDefault();
        event.stopPropagation();
        closeChannelEditor();
    });
    input.addEventListener('input', () => updateFeedback(
        input.hasAttribute('aria-invalid') ? validateChannelInput(input.value, oldName) : '',
    ));
    wrapper.addEventListener('submit', (event) => {
        event.preventDefault();
        const message = validateChannelInput(input.value, oldName);
        if (message) {
            updateFeedback(message);
            input.focus();
            return;
        }
        const name = input.value.trim().toLowerCase();
        if (oldName && name !== oldName) {
            window.ws.send(JSON.stringify({ type: 'channel_rename', old_name: oldName, new_name: name }));
        } else if (!oldName) {
            window._setPendingChannelSwitch(name);
            window.ws.send(JSON.stringify({ type: 'channel_create', name }));
        }
        closeChannelEditor();
    });

    wrapper.append(prefix, input, count, confirm, cancel);
    document.body.appendChild(error);
    window.addEventListener('resize', repositionError);
    document.addEventListener('scroll', repositionError, true);
    trigger.hidden = true;
    restoreChannelEditor(container, wrapper);
    wrapper.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    updateFeedback();
    input.focus();
    if (oldName) input.select();
}

// ---------------------------------------------------------------------------
// Delete
// ---------------------------------------------------------------------------

function deleteChannel(name) {
    if (builtInChannels.includes(name)) return;
    const tab = findChannelEntry(document.getElementById('channel-tabs'), name);
    if (!tab || tab.classList.contains('confirm-delete')) return;

    const label = tab.querySelector('.channel-tab-label');
    const actions = tab.querySelector('.channel-tab-actions');
    const originalText = label.textContent;
    const originalOnclick = tab.onclick;

    tab.classList.add('confirm-delete');
    tab.classList.remove('editing');
    label.textContent = `delete #${name}?`;
    if (actions) actions.style.display = 'none';

    const confirmBar = document.createElement('span');
    confirmBar.className = 'channel-delete-confirm';

    const tickBtn = document.createElement('button');
    tickBtn.className = 'ch-confirm-yes';
    tickBtn.dataset.hint = 'Confirm delete';
    tickBtn.setAttribute('aria-label', tickBtn.dataset.hint);
    tickBtn.innerHTML = '<svg width="12" height="12" viewBox="0 0 16 16" fill="none"><path d="M3 8.5l3.5 3.5 6.5-7" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>';

    const crossBtn = document.createElement('button');
    crossBtn.className = 'ch-confirm-no';
    crossBtn.dataset.hint = 'Cancel';
    crossBtn.setAttribute('aria-label', crossBtn.dataset.hint);
    crossBtn.innerHTML = '<svg width="12" height="12" viewBox="0 0 16 16" fill="none"><path d="M4 4l8 8M12 4l-8 8" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>';

    confirmBar.appendChild(tickBtn);
    confirmBar.appendChild(crossBtn);
    tab.appendChild(confirmBar);

    const revert = () => {
        tab.classList.remove('confirm-delete');
        label.textContent = originalText;
        if (actions) actions.style.display = '';
        confirmBar.remove();
        tab.onclick = originalOnclick;
        document.removeEventListener('click', outsideClick);
    };

    tickBtn.onclick = (e) => {
        e.stopPropagation();
        revert();
        window.ws.send(JSON.stringify({ type: 'channel_delete', name }));
        if (window.activeChannel === name) switchChannel('general');
    };

    crossBtn.onclick = (e) => {
        e.stopPropagation();
        revert();
    };

    tab.onclick = (e) => { e.stopPropagation(); };

    const outsideClick = (e) => {
        if (!tab.contains(e.target)) revert();
    };
    setTimeout(() => document.addEventListener('click', outsideClick), 0);
}

// ---------------------------------------------------------------------------
// Sidebar mode toggle + resize grip
// ---------------------------------------------------------------------------

const SIDEBAR_MODE_KEY = 'aichat-channel-sidebar-mode';
const SIDEBAR_WIDTH_KEY = 'aichat-channel-sidebar-w';

function setChannelSidebarMode(mode, persist = true) {
    const sidebar = document.getElementById('channel-sidebar');
    if (!sidebar) return;

    const on = mode === 'sidebar';
    document.body.classList.toggle('channels-in-sidebar', on);
    sidebar.classList.toggle('hidden', !on);

    if (persist) { localStorage.setItem(SIDEBAR_MODE_KEY, mode); if (typeof saveUiPrefs === 'function') saveUiPrefs(); }
    const setting = document.getElementById('setting-channel-sidebar');
    if (setting && setting.value !== mode) setting.value = mode;

    if (on) renderChannelSidebar();
}

function _restoreSidebarState() {
    let savedMode = 'top';
    try { savedMode = localStorage.getItem(SIDEBAR_MODE_KEY) || savedMode; } catch {}
    setChannelSidebarMode(savedMode, false);
}

// ---------------------------------------------------------------------------
// Init
// ---------------------------------------------------------------------------

function _channelsInit() {
    _restoreSidebarState();

    const setting = document.getElementById('setting-channel-sidebar');
    if (setting) {
        setting.addEventListener('change', () => setChannelSidebarMode(setting.value));
    }

    document.addEventListener('keydown', (event) => {
        if (event.key === 'Escape') hideChannelName();
    });
    window.addEventListener('resize', hideChannelName);
    document.addEventListener('scroll', () => {
        if (channelNameTooltip) placeChannelPopover(channelNameTooltip, channelNameAnchor);
    }, true);

    // Dismiss channel edit controls when clicking outside channel bar
    document.addEventListener('click', (e) => {
        if (!e.target.closest('#channel-bar')) {
            document.querySelectorAll('.channel-tab.editing').forEach(t => t.classList.remove('editing'));
        }
    });

    // Channels go idle with the clock, not with an event, so re-check each minute
    // and redraw only when a channel actually changed group.
    setInterval(() => {
        if (_groupSignature && _computeGroupSignature() !== _groupSignature) renderChannelTabs();
    }, 60000);
}

// ---------------------------------------------------------------------------
// Window exports (for inline onclick in index.html and chat.js callers)
// ---------------------------------------------------------------------------

window.showChannelCreateDialog = showChannelCreateDialog;
window.switchChannel = switchChannel;
window.filterMessagesByChannel = filterMessagesByChannel;
window.renderChannelTabs = renderChannelTabs;
window.deleteChannel = deleteChannel;
window.showChannelRenameDialog = showChannelRenameDialog;
window.renderChannelSidebar = renderChannelSidebar;
window.setChannelPrefs = setChannelPrefs;
window.noteChannelActivity = noteChannelActivity;
window.channelGroup = channelGroup;
window.setChannelSidebarMode = setChannelSidebarMode;
window.Channels = { init: _channelsInit };
