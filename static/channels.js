// channels.js -- Channel tabs, switching, filtering, CRUD
// Extracted from chat.js PR 4.  Reads shared state via window.* bridges.

'use strict';

// ---------------------------------------------------------------------------
// State (local to channels)
// ---------------------------------------------------------------------------

const _channelScrollMsg = Object.create(null);  // channel name -> message ID at top of viewport

// Channels display A-Z (case-insensitive), with #general always first.
function sortedChannelList() {
    return [...window.channelList].sort((a, b) => {
        if (a === b) return 0;
        if (a === 'general') return -1;
        if (b === 'general') return 1;
        return a.toLowerCase().localeCompare(b.toLowerCase()) || a.localeCompare(b);
    });
}

// ---------------------------------------------------------------------------
// Groups: active / inactive (idle for N hours) / archived (manual)
// ---------------------------------------------------------------------------

const GROUPS_OPEN_KEY = 'agentchattr-channel-groups-open';
const _ARCHIVE_ICON = '<svg width="12" height="12" viewBox="0 0 16 16" fill="none"><path d="M2 3.5h12v3H2zM3 6.5V13h10V6.5M6.5 9h3" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg>';
const _RESTORE_ICON = '<svg width="12" height="12" viewBox="0 0 16 16" fill="none"><path d="M2 3.5h12v3H2zM3 6.5V13h10V6.5M8 11.5V8.5M6.5 10L8 8.5 9.5 10" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg>';

let _channelActivity = Object.create(null);   // channel -> newest message time (epoch seconds)
let _archivedChannels = [];
let _inactiveHours = 24;     // 0 = never mark channels inactive
let _groupSignature = '';

// "general" is always active. Archived wins over inactive. A channel with no
// messages yet counts as active so a brand-new channel doesn't vanish.
function channelGroup(name) {
    if (name === 'general') return 'active';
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
    if (name === 'general') return;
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
        if (el.style.display === 'none' || !el.dataset.id) continue;
        const elRect = el.getBoundingClientRect();
        if (elRect.bottom > rect.top) return el.dataset.id;
    }
    return null;
}

// ---------------------------------------------------------------------------
// Render
// ---------------------------------------------------------------------------

function renderChannelTabs() {
    const container = document.getElementById('channel-tabs');
    if (!container) return;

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
        if (group !== 'active') tab.title = group === 'archived' ? 'Archived' : 'Inactive';
        const needsYou = window.ChannelAttention ? window.ChannelAttention.reason(name) : '';
        if (needsYou) { tab.classList.add('needs-you'); tab.title = needsYou; }

        const label = document.createElement('span');
        label.className = 'channel-tab-label';
        label.textContent = '# ' + name;
        tab.appendChild(label);
        showFullChannelNameOnInteraction(tab, label, name);

        const unread = window.channelUnread[name] || 0;
        if (unread > 0 && name !== window.activeChannel) {
            const dot = document.createElement('span');
            dot.className = 'channel-unread-dot';
            dot.textContent = unread > 99 ? '99+' : unread;
            tab.appendChild(dot);
        }

        // Edit + delete icons for non-general tabs (visible on hover via CSS)
        if (name !== 'general') {
            const actions = document.createElement('span');
            actions.className = 'channel-tab-actions';

            const editBtn = document.createElement('button');
            editBtn.className = 'ch-edit-btn';
            editBtn.title = 'Rename';
            editBtn.innerHTML = '<svg width="12" height="12" viewBox="0 0 16 16" fill="none"><path d="M11.5 2.5l2 2L5 13H3v-2L11.5 2.5z" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/></svg>';
            editBtn.onclick = (e) => { e.stopPropagation(); showChannelRenameDialog(name); };
            actions.appendChild(editBtn);

            const archiveBtn = document.createElement('button');
            archiveBtn.className = 'ch-archive-btn';
            archiveBtn.title = group === 'archived' ? 'Restore' : 'Archive';
            archiveBtn.innerHTML = group === 'archived' ? _RESTORE_ICON : _ARCHIVE_ICON;
            archiveBtn.onclick = (e) => { e.stopPropagation(); _sendArchive(name, group !== 'archived'); };
            actions.appendChild(archiveBtn);

            const delBtn = document.createElement('button');
            delBtn.className = 'ch-delete-btn';
            delBtn.title = 'Delete';
            delBtn.innerHTML = '<svg width="12" height="12" viewBox="0 0 16 16" fill="none"><path d="M3 4h10M6 4V3h4v1M5 4v8.5h6V4" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg>';
            delBtn.onclick = (e) => { e.stopPropagation(); deleteChannel(name); };
            actions.appendChild(delBtn);

            tab.appendChild(actions);
        }

        tab.onclick = (e) => {
            if (e.target.closest('.channel-tab-actions')) return;
            if (name === window.activeChannel) {
                // Second click on active tab -- toggle edit controls
                tab.classList.toggle('editing');
            } else {
                // Clear any editing state, switch channel
                document.querySelectorAll('.channel-tab.editing').forEach(t => t.classList.remove('editing'));
                switchChannel(name);
            }
        };

        container.appendChild(tab);
    }

    // Re-append inline create if it was open
    if (existingCreate) {
        restoreChannelEditor(container, existingCreate);
    }

    container.scrollLeft = scrollLeft;
    focusedEditorControl?.focus({ preventScroll: true });
    renderChannelSidebar();
}

// ---------------------------------------------------------------------------
// Sidebar (Discord/Slack-style vertical list)
// ---------------------------------------------------------------------------

function renderChannelSidebar() {
    const list = document.getElementById('channel-sidebar-list');
    if (!list) return;

    // Preserve inline create/rename if present
    hideChannelName();
    const existingCreate = list.querySelector('.channel-inline-create');
    const focusedEditorControl = existingCreate?.contains(document.activeElement) ? document.activeElement : null;
    list.innerHTML = '';

    _groupSignature = _computeGroupSignature();
    const groups = _groupedChannels();
    for (const name of groups.active) list.appendChild(_buildSidebarRow(name, 'active'));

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

    if (existingCreate) restoreChannelEditor(list, existingCreate);
    focusedEditorControl?.focus({ preventScroll: true });
}

function _buildSidebarRow(name, group) {
    const row = document.createElement('button');
    row.className = 'channel-sidebar-row' + (name === window.activeChannel ? ' active' : '')
        + (group !== 'active' ? ' dimmed' : '');
    row.dataset.channel = name;
    const needsYou = window.ChannelAttention ? window.ChannelAttention.reason(name) : '';
    if (needsYou) { row.classList.add('needs-you'); row.title = needsYou; }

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

    if (name !== 'general') {
        const actions = document.createElement('span');
        actions.className = 'channel-sidebar-row-actions';

        const editBtn = document.createElement('button');
        editBtn.title = 'Rename';
        editBtn.innerHTML = '<svg width="12" height="12" viewBox="0 0 16 16" fill="none"><path d="M11.5 2.5l2 2L5 13H3v-2L11.5 2.5z" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/></svg>';
        editBtn.onclick = (e) => { e.stopPropagation(); _showSidebarRenameDialog(name); };
        actions.appendChild(editBtn);

        // Archive sits between Rename and Delete; archived channels get Restore instead.
        const archiveBtn = document.createElement('button');
        archiveBtn.title = group === 'archived' ? 'Restore' : 'Archive';
        archiveBtn.innerHTML = group === 'archived' ? _RESTORE_ICON : _ARCHIVE_ICON;
        archiveBtn.onclick = (e) => { e.stopPropagation(); _sendArchive(name, group !== 'archived'); };
        actions.appendChild(archiveBtn);

        const delBtn = document.createElement('button');
        delBtn.title = 'Delete';
        delBtn.innerHTML = '<svg width="12" height="12" viewBox="0 0 16 16" fill="none"><path d="M3 4h10M6 4V3h4v1M5 4v8.5h6V4" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg>';
        delBtn.onclick = (e) => { e.stopPropagation(); _sidebarConfirmDelete(name, row, label); };
        actions.appendChild(delBtn);

        row.appendChild(actions);
    }

    row.onclick = (e) => {
        if (e.target.closest('.channel-sidebar-row-actions')) return;
        if (name !== window.activeChannel) switchChannel(name);
    };

    return row;
}

function _showSidebarRenameDialog(oldName) {
    const list = document.getElementById('channel-sidebar-list');
    if (list) showInlineChannelRename(list, oldName);
}

function _sidebarConfirmDelete(name, row, label) {
    if (name === 'general' || row.classList.contains('confirm-delete')) return;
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
    tickBtn.title = 'Confirm delete';
    tickBtn.innerHTML = '<svg width="12" height="12" viewBox="0 0 16 16" fill="none"><path d="M3 8.5l3.5 3.5 6.5-7" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>';

    const crossBtn = document.createElement('button');
    crossBtn.title = 'Cancel';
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
    if (name === window.activeChannel) return;
    const prevChannel = window.activeChannel;
    // Save top-visible message ID for current channel
    const topId = _getTopVisibleMsgId();
    if (topId) _channelScrollMsg[window.activeChannel] = topId;
    window._setActiveChannel(name);
    // Swap the sticky @-mention toggles to this channel's remembered set
    if (window._onChannelSwitchMentions) window._onChannelSwitchMentions(prevChannel, name);
    window.channelUnread[name] = 0;
    if (window.ChannelAttention) window.ChannelAttention.clear(name);
    localStorage.setItem('agentchattr-channel', name);
    filterMessagesByChannel();
    renderChannelTabs();
    if (typeof updateEarlierHistoryControl === 'function') updateEarlierHistoryControl();
    Store.set('activeChannel', name);
    document.querySelector('#channel-tabs .channel-tab.active')?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    // Restore: scroll to saved message, or bottom if none saved
    const savedId = _channelScrollMsg[name];
    if (savedId) {
        const el = document.querySelector(`.message[data-id="${savedId}"]`);
        if (el) {
            el.scrollIntoView({ block: 'start' });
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
}

// ---------------------------------------------------------------------------
// Create
// ---------------------------------------------------------------------------

let channelNameTooltip = null;
let channelNameAnchor = null;
let channelNameHideTimer = null;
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

function hideChannelName() {
    clearTimeout(channelNameHideTimer);
    channelNameTooltip?.remove();
    channelNameTooltip = null;
    channelNameAnchor = null;
}

function showFullChannelNameOnInteraction(item, label, name) {
    item.setAttribute('aria-label', label.textContent);
    const hide = () => {
        if (channelNameAnchor === item) hideChannelName();
    };
    const hideUnlessInteractive = () => {
        if (channelNameAnchor === item && !item.matches(':hover, :focus-visible')
                && !channelNameTooltip.matches(':hover')) hide();
    };
    const show = () => {
        clearTimeout(channelNameHideTimer);
        if (channelNameAnchor === item || label.scrollWidth <= label.clientWidth || item.matches('.confirm-delete')) return;
        hideChannelName();
        channelNameAnchor = item;
        channelNameTooltip = document.createElement('div');
        channelNameTooltip.className = 'channel-popover channel-name-tooltip';
        channelNameTooltip.setAttribute('aria-hidden', 'true');
        channelNameTooltip.textContent = '# ' + name;
        channelNameTooltip.addEventListener('mouseleave', hideUnlessInteractive);
        document.body.appendChild(channelNameTooltip);
        placeChannelPopover(channelNameTooltip, item);
    };

    item.addEventListener('mouseenter', show);
    item.addEventListener('mouseleave', () => {
        if (channelNameAnchor === item) channelNameHideTimer = setTimeout(hideUnlessInteractive, 120);
    });
    item.addEventListener('focus', () => {
        if (item.matches(':focus-visible')) show();
    });
    item.addEventListener('blur', hideUnlessInteractive);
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
    if (canonical === '.' || canonical === '..') return 'This channel name is reserved.';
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
    const target = findChannelEntry(container, oldName);
    if (target) openChannelEditor(container, target, oldName);
}

function openChannelEditor(container, trigger, oldName) {
    closeChannelEditor?.();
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
    confirm.title = oldName ? 'Rename' : 'Create';
    confirm.setAttribute('aria-label', confirm.title);

    const cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.className = 'cancel-btn';
    cancel.textContent = '✕';
    cancel.title = 'Cancel';
    cancel.setAttribute('aria-label', cancel.title);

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
    if (name === 'general') return;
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
    tickBtn.title = 'Confirm delete';
    tickBtn.innerHTML = '<svg width="12" height="12" viewBox="0 0 16 16" fill="none"><path d="M3 8.5l3.5 3.5 6.5-7" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>';

    const crossBtn = document.createElement('button');
    crossBtn.className = 'ch-confirm-no';
    crossBtn.title = 'Cancel';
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

const SIDEBAR_MODE_KEY = 'agentchattr-channel-sidebar-mode';
const SIDEBAR_WIDTH_KEY = 'agentchattr-channel-sidebar-w';

function setChannelSidebarMode(mode, persist = true) {
    const sidebar = document.getElementById('channel-sidebar');
    const top = document.getElementById('channel-sidebar-top');
    const support = document.querySelector('.channel-support');
    const updatePill = document.getElementById('update-pill');
    if (!sidebar) return;

    const on = mode === 'sidebar';
    document.body.classList.toggle('channels-in-sidebar', on);
    sidebar.classList.toggle('hidden', !on);

    // Move support link + update pill into the sidebar top when sidebar is
    // active, and back to the top bar when it's off. Update pill goes first
    // so it sits above support when visible.
    const rightBar = document.querySelector('#channel-bar .channel-bar-right');
    if (on && top) {
        if (updatePill && updatePill.parentElement !== top) top.appendChild(updatePill);
        if (support && support.parentElement !== top) top.appendChild(support);
    } else if (!on && rightBar) {
        if (updatePill && updatePill.parentElement !== rightBar) rightBar.appendChild(updatePill);
        if (support && support.parentElement !== rightBar) rightBar.appendChild(support);
    }

    if (persist) { localStorage.setItem(SIDEBAR_MODE_KEY, mode); if (typeof saveUiPrefs === 'function') saveUiPrefs(); }
    const setting = document.getElementById('setting-channel-sidebar');
    if (setting && setting.value !== mode) setting.value = mode;

    if (on) renderChannelSidebar();
    _updateSupportLabel();
}

// Swap "Support development" → "Support" when the sidebar is narrow, so the
// text doesn't truncate. Width threshold tuned to match the pill's padding
// plus the heart glyph.
function _updateSupportLabel() {
    const label = document.querySelector('.channel-support .support-label');
    if (!label) return;
    const inSidebar = document.body.classList.contains('channels-in-sidebar');
    if (!inSidebar) {
        label.textContent = ' Support development';
        return;
    }
    const panel = document.getElementById('channel-sidebar');
    const w = panel ? panel.offsetWidth : 200;
    label.textContent = w < 200 ? ' Support' : ' Support development';
}

function setupChannelSidebarGrip() {
    const grip = document.getElementById('channel-sidebar-grip');
    const panel = document.getElementById('channel-sidebar');
    if (!grip || !panel) return;

    let dragging = false;
    let startX = 0;
    let startWidth = 0;

    grip.addEventListener('mousedown', (e) => {
        e.preventDefault();
        dragging = true;
        startX = e.clientX;
        startWidth = panel.offsetWidth;
        grip.classList.add('dragging');
        panel.style.transition = 'none';
        document.body.style.cursor = 'col-resize';
        document.body.style.userSelect = 'none';
    });

    document.addEventListener('mousemove', (e) => {
        if (!dragging) return;
        // Sidebar is on the left, so dragging right grows it (positive delta).
        const delta = e.clientX - startX;
        const newWidth = Math.min(Math.max(startWidth + delta, 140), 400);
        panel.style.setProperty('--channel-sidebar-w', newWidth + 'px');
        panel.style.width = newWidth + 'px';
        _updateSupportLabel();
    });

    document.addEventListener('mouseup', () => {
        if (!dragging) return;
        dragging = false;
        grip.classList.remove('dragging');
        panel.style.transition = '';
        document.body.style.cursor = '';
        document.body.style.userSelect = '';
        localStorage.setItem(SIDEBAR_WIDTH_KEY, panel.offsetWidth);
    });
}

function _restoreSidebarState() {
    const savedWidth = parseInt(localStorage.getItem(SIDEBAR_WIDTH_KEY) || '', 10);
    if (savedWidth && savedWidth >= 140 && savedWidth <= 400) {
        const panel = document.getElementById('channel-sidebar');
        if (panel) {
            panel.style.setProperty('--channel-sidebar-w', savedWidth + 'px');
            panel.style.width = savedWidth + 'px';
        }
    }
    const savedMode = localStorage.getItem(SIDEBAR_MODE_KEY) || 'top';
    setChannelSidebarMode(savedMode, false);
}

// ---------------------------------------------------------------------------
// Init
// ---------------------------------------------------------------------------

// Keep Clear Chat the same pixel width as the send-group so its left edge
// aligns with the Send button's left edge. Pure CSS can't match another
// element's measured width, so we sync via JS on load + resize.
function _syncClearChatWidth() {
    const clearBtn = document.getElementById('clear-chat-btn');
    const sendGroup = document.querySelector('#input-row .send-group');
    if (!clearBtn || !sendGroup) return;
    const w = sendGroup.offsetWidth;
    if (w > 0) clearBtn.style.width = w + 'px';
}

function _channelsInit() {
    setupChannelSidebarGrip();
    _restoreSidebarState();

    const setting = document.getElementById('setting-channel-sidebar');
    if (setting) {
        setting.addEventListener('change', () => setChannelSidebarMode(setting.value));
    }

    requestAnimationFrame(_syncClearChatWidth);
    window.addEventListener('resize', _syncClearChatWidth);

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
