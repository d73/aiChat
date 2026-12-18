// --- WebSocket ---

function renderLogStatus(data) {
    const warning = document.getElementById('log-warning');
    data = data || {};
    warning.hidden = !data.error;
    document.getElementById('log-warning-path').textContent = data.path || '';
    document.getElementById('log-warning-error').textContent = data.error || '';
}

function handleServerEvent(event) {
    if (event.type === 'restart_countdown') return window.showRestartNotice(event);
    if (event.type === 'mention_receipts') return window.MentionReceipts?.refresh();
    if (event.type === 'log_status') {
        renderLogStatus(event.data);
        return;
    }
    const settingsAfterRename = event.type === 'settings'
        && pendingLiveEvents.some(pending => pending.type === 'channel_renamed');
    if (historyLoading && (settingsAfterRename
        || ['message', 'edit', 'message_update', 'delete', 'clear', 'channel_renamed', 'agent_renamed'].includes(event.type))) {
        pendingLiveEvents.push(event);
        return;
    }
    if (event.type === 'history') {
        pendingHistory.push(...event.messages);
        scheduleHistoryRender();
        return;
    }
    if (event.type === 'history_complete') {
        earlierHistory = Object.assign(Object.create(null), event.has_more);
        historyReceived = true;
        scheduleHistoryRender();
        return;
    }
    if (event.type === 'history_earlier') {
        prependEarlierHistory(event);
        return;
    }
    // Emit through Hub for modules to subscribe (PR 1 seam)
    Hub.emit(event.type, event);
    if (event.type === 'message_update') {
        // Re-render an updated message in-place (e.g. decision card resolved)
        const updated = event.message;
        if (updated && updated.id != null) {
            const existing = document.querySelector(`.message[data-id="${updated.id}"]`);
            if (existing?.dataset.channel === 'system') {
                updateSystemRow(existing, updated);
                window.SystemChannel.groupRegistrations(document.getElementById('messages'), activeChannel === 'system');
                if (activeChannel === 'system') window.SystemChannel.applyFilter();
                return;
            }
            updateDecisionCard(existing, updated);
        }
    } else if (event.type === 'message') {
        if (document.getElementById(`message-${event.data.id}`)) return;
        if (event.data.channel !== 'system' && soundEnabled && mentionsUser(event.data.text) && (document.hidden || !document.hasFocus()) && event.data.type !== 'join' && event.data.type !== 'leave' && event.data.type !== 'summary' && event.data.sender && event.data.sender.toLowerCase() !== username.toLowerCase()) {
            playNotificationSound(event.data.sender);
        }
        appendMessage(event.data);
    } else if (event.type === 'agent_renamed') {
        // Only legacy messages rely on sender names during a rename.
        document.querySelectorAll('#messages .message[data-sender]').forEach(el => {
            if (!el.dataset.senderIdentity && el.dataset.senderKind !== 'human' && el.dataset.sender === event.old_name) {
                el.dataset.sender = event.new_name;
            }
        });
        recolorMessages();
    } else if (event.type === 'agents') {
        applyAgentConfig(event.data);
    } else if (event.type === 'base_colors') {
        baseColors = event.data || {};
        recolorMessages();
    } else if (event.type === 'todos') {
        todos = {};
        for (const [id, status] of Object.entries(event.data || {})) {
            todos[parseInt(id)] = status;
        }
        todoSummaries = {};
        if (event.messages && typeof event.messages === 'object') {
            for (const [id, summary] of Object.entries(event.messages)) {
                todoSummaries[parseInt(id)] = summary;
            }
        }
        if (!document.getElementById('pins-panel').classList.contains('hidden')) renderTodosPanel();
    } else if (event.type === 'todo_update') {
        const d = event.data;
        if (d.status === null) {
            delete todos[d.id];
            delete todoSummaries[d.id];
        } else {
            todos[d.id] = d.status;
            if (event.message) {
                todoSummaries[d.id] = event.message;
            } else if (todoSummaries[d.id]) {
                todoSummaries[d.id].status = d.status;
            }
        }
        updateTodoState(d.id, d.status);
    } else if (event.type === 'status') {
        window.ChannelAttention?.noteStatus(event.data);
        composer.mentions.updateMentionRoles(event.data);
        presenceUi.updateStatus(event.data);
        window.MentionReceipts?.presence(event.data);
        refreshRuleRoster(agentConfig, event.data);
    } else if (event.type === 'typing') {
        updateTyping(event.agent, event.active);
    } else if (event.type === 'agent_colors_saved') {
        handleAgentColorsSaved(event);
    } else if (event.type === 'decision_mail') {
        window.DecisionMailIndicators.update(event.data ?? event);
    } else if (event.type === 'settings') {
        applySettings(event.data, event.typography_request_id);
    } else if (event.type === 'delete') {
        handleDeleteBroadcast(event.ids);
    } else if (event.type === 'rules' || event.type === 'decisions') {
        rules = event.data || [];
        renderRulesPanel();
        updateRulesBadge();
    } else if (event.type === 'rule' || event.type === 'decision') {
        handleRuleEvent(event.action, event.data);
    } else if (event.type === 'hats') {
        agentHats = event.data || {};
        updateAllHats();
    } else if (event.type === 'schedules') {
        schedulesList = event.data || [];
        renderSchedulesPanel();
    } else if (event.type === 'schedule') {
        handleScheduleEvent(event.action, event.data);
    } else if (event.type === 'pending_instance') {
        // A new 2nd+ instance registered — queue naming lightbox
        _pendingNameQueue.push({
            name: event.name,
            label: event.label || event.name,
            color: event.color || '#888',
            base: event.base || '',
        });
        _showNextPendingName();
    } else if (event.type === 'channel_renamed') {
        const hadEarlier = earlierHistory[event.old_name];
        resetEarlierHistory(event.old_name);
        earlierHistory[event.new_name] = hadEarlier;
        // Migrate per-channel client state to the new name
        const channelIndex = channelList.indexOf(event.old_name);
        if (channelIndex !== -1) {
            channelList = [...channelList];
            channelList[channelIndex] = event.new_name;
        }
        if (channelUnread[event.old_name] !== undefined) {
            channelUnread[event.new_name] = channelUnread[event.old_name];
            delete channelUnread[event.old_name];
        }
        composer.mentions.renameChannel(event.old_name, event.new_name);
        if (pendingChannelSwitch === event.old_name) {
            pendingChannelSwitch = event.new_name;
        }
        // Migrate data-channel on existing DOM elements
        const container = document.getElementById('messages');
        for (const el of container.children) {
            if ((el.dataset.channel || 'general') === event.old_name) {
                el.dataset.channel = event.new_name;
            }
        }
        // Update per-channel date tracking
        if (lastMessageDates[event.old_name]) {
            lastMessageDates[event.new_name] = lastMessageDates[event.old_name];
            delete lastMessageDates[event.old_name];
        }
        // Update active channel if we were on the renamed one
        if (activeChannel === event.old_name) {
            window._setActiveChannel(event.new_name);
            localStorage.setItem('aichat-channel', event.new_name);
            Store.set('activeChannel', event.new_name);
        }
        filterMessagesByChannel();
        if (event.data) applySettings(event.data);
        else renderChannelTabs();
        updateEarlierHistoryControl();
    } else if (event.type === 'edit') {
        // A message was edited/demoted — re-render it in place
        const updatedMsg = event.message;
        if (updatedMsg && updatedMsg.id != null) {
            const el = document.querySelector(`.message[data-id="${updatedMsg.id}"]`);
            if (el) {
                if (el.dataset.channel === 'system') {
                    updateSystemRow(el, updatedMsg);
                    window.SystemChannel.groupRegistrations(document.getElementById('messages'), activeChannel === 'system');
                    if (activeChannel === 'system') window.SystemChannel.applyFilter();
                    return;
                }
                // Insert a fresh message after the old one, then remove the old
                const placeholder = document.createElement('div');
                el.after(placeholder);
                el.remove();
                // Temporarily hijack container to insert at the right spot
                const container = document.getElementById('messages');
                appendMessage(updatedMsg, { history: true });
                // Move the newly appended message to where the old one was
                const newEl = container.lastElementChild;
                if (newEl && newEl.dataset.id == updatedMsg.id) {
                    placeholder.replaceWith(newEl);
                } else {
                    placeholder.remove();
                }
            }
        }
    } else if (event.type === 'clear') {
        const _clearDbgList = document.getElementById('jobs-list');
        const _clearDbgBefore = _clearDbgList ? _clearDbgList.children.length : -1;
        console.log('CLEAR_DEBUG clear event received, channel=' + (event.channel || 'ALL'), 'jobs-panel-children-before=' + _clearDbgBefore);
        const clearChannel = event.channel || null;
        resetEarlierHistory(clearChannel);
        if (clearChannel) {
            // Per-channel clear: remove only messages from that channel
            const container = document.getElementById('messages');
            const toRemove = [];
            for (const el of container.children) {
                const isDivider = el.classList.contains('date-divider');
                if ((el.dataset.id || el.dataset.systemFirstId || isDivider) && (el.dataset.channel || 'general') === clearChannel) {
                    toRemove.push(el);
                }
            }
            toRemove.forEach(el => el.remove());
            // Clean up orphaned date dividers and reset tracking
            delete lastMessageDates[clearChannel];
            filterMessagesByChannel();
        } else {
            // Full clear (all channels)
            document.getElementById('messages').innerHTML = '';
            lastMessageDate = null;
            lastMessageDates = Object.create(null);
        }
        dayFloatRefresh();
        requestAnimationFrame(() => {
            const _clearDbgAfter = _clearDbgList ? _clearDbgList.children.length : -1;
            console.log('CLEAR_DEBUG after clear (next frame), jobs-panel-children=' + _clearDbgAfter);
        });
    } else if (event.type === 'reload') {
        // Server requests full page reload (e.g. after import)
        location.reload();
    }
}

function setReconnecting(value) {
    if (reconnecting === value) return;
    reconnecting = value;
    document.getElementById('connection-status').textContent = value
        ? 'Reconnecting to aiChat…'
        : 'Reconnected to aiChat.';
}

function connectWebSocket() {
    historyNeedsReset = ws !== null;
    historyGeneration++;
    historyScheduled = false;
    historyLoading = true;
    historyReceived = false;
    pendingHistory = [];
    pendingLiveEvents = [];
    resetEarlierHistory();
    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    const socket = new WebSocket(`${proto}://${location.host}/ws?token=${encodeURIComponent(SESSION_TOKEN)}`);
    ws = socket;

    socket.onopen = () => {
        if (ws !== socket) return;
        window.MentionReceipts?.refresh();
        window.DecisionMailIndicators.load(SESSION_TOKEN);
        console.log('WebSocket connected');
        setReconnecting(false);
        if (reconnectTimer) {
            clearTimeout(reconnectTimer);
            reconnectTimer = null;
        }
        if (pendingAppearanceSettings.size) {
            saveAppearanceSettings(Object.fromEntries(
                Array.from(pendingAppearanceSettings, ([key, { value }]) => [key, value]),
            ));
        }
    };

    socket.onmessage = (e) => {
        if (ws === socket) handleServerEvent(JSON.parse(e.data));
    };

    socket.onclose = (e) => {
        if (ws !== socket) return;
        window.HeaderToolbar.resetActivityRevision();
        window.updateSidebarAgents?.({});
        receivedColorSettings = false;
        latestAgentColorRevision = -1;
        colorRequest = null;
        // Server sends 4003 when session token is invalid (server restarted).
        // Auto-reload to pick up the fresh token from the new HTML page.
        if (e.code === 4003) {
            console.warn('Session token rejected (server restarted?) — reloading page...');
            location.reload();
            return;
        }
        console.log('Disconnected, reconnecting in 2s...');
        setReconnecting(true);
        resetEarlierHistory();
        soundEnabled = false;  // suppress sounds during reconnect history replay
        historyGeneration++;
        historyScheduled = false;
        historyLoading = true;
        historyReceived = false;
        pendingHistory = [];
        pendingLiveEvents = [];
        setHistoryIndicator(true);
        reconnectTimer = setTimeout(connectWebSocket, 2000);
    };

    socket.onerror = (err) => {
        if (ws !== socket) return;
        console.error('WebSocket error:', err);
        socket.close();
    };
}
