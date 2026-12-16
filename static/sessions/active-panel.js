export function createActiveSessionPanel(hub, store) {
    let activeSession = null;
    let activeSessionsByChannel = Object.create(null);
    let sessionIndicatorTargetChannel = null;

    async function fetchAllActiveSessions() {
        try {
            const res = await fetch('/api/sessions/active-all', { headers: { 'X-Session-Token': window.SESSION_TOKEN } });
            if (res.ok) {
                const sessions = await res.json();
                activeSessionsByChannel = Object.create(null);
                (sessions || []).forEach(session => {
                    const channel = session?.channel || 'general';
                    activeSessionsByChannel[channel] = session;
                });
                activeSession = activeSessionsByChannel[window.activeChannel] || null;
                updateSessionBar();
            }
        } catch (e) {
            console.warn('Failed to fetch active sessions', e);
        }
    }

    async function fetchActiveSession(channelName) {
        if (channelName === undefined) channelName = window.activeChannel;
        try {
            const res = await fetch(`/api/sessions/active?channel=${encodeURIComponent(channelName)}`, { headers: { 'X-Session-Token': window.SESSION_TOKEN } });
            if (res.ok) {
                const data = await res.json();
                if (data) activeSessionsByChannel[channelName] = data;
                else delete activeSessionsByChannel[channelName];
                if (channelName !== window.activeChannel) return;
                activeSession = data;
                updateSessionBar();
            }
        } catch (e) {
            console.warn('Failed to fetch active session', e);
        }
    }

    // ---------------------------------------------------------------------------
    // WebSocket event handler
    // ---------------------------------------------------------------------------

    function handleSessionEvent(action, session) {
        if (!session) return;
        const channel = session.channel || 'general';

        if (action === 'create' || action === 'update') {
            activeSessionsByChannel[channel] = session;
            if (channel === window.activeChannel) {
                activeSession = session;
            }
        } else if (action === 'complete' || action === 'interrupt') {
            delete activeSessionsByChannel[channel];
            if (channel === window.activeChannel) {
                activeSession = null;
            }
            // Highlight the output message
            if (channel === window.activeChannel && action === 'complete' && session.output_message_id) {
                highlightSessionOutput(session.output_message_id);
            }
        }
        updateSessionBar();
    }

    // ---------------------------------------------------------------------------
    // Session bar
    // ---------------------------------------------------------------------------

    function updateSessionBar() {
        const bar = document.getElementById('session-bar');
        if (!bar) return;
        const templateEl = bar.querySelector('.session-template');
        const phaseEl = bar.querySelector('.session-phase');
        const waitingEl = bar.querySelector('.session-waiting');
        const endBtn = document.getElementById('session-end-btn');
        const jumpBtn = document.getElementById('session-jump-btn');

        if (!activeSession) {
            const otherSessions = Object.values(activeSessionsByChannel)
                .filter(session => session && (session.channel || 'general') !== window.activeChannel);

            if (!otherSessions.length) {
                clearEndSessionConfirm();
                sessionIndicatorTargetChannel = null;
                bar.classList.add('hidden');
                bar.classList.remove('session-elsewhere');
                return;
            }

            const target = otherSessions[0];
            const extraCount = otherSessions.length - 1;
            const targetChannel = target.channel || 'general';
            const targetName = target.template_name || target.template_id || 'Session';
            const channelListText = otherSessions.map(session => `#${session.channel || 'general'}`).join(', ');

            sessionIndicatorTargetChannel = targetChannel;
            clearEndSessionConfirm();
            bar.classList.remove('hidden');
            bar.classList.add('session-elsewhere');
            templateEl.textContent = otherSessions.length === 1
                ? `Session active in #${targetChannel}`
                : `${otherSessions.length} sessions active elsewhere`;
            phaseEl.textContent = otherSessions.length === 1
                ? targetName
                : channelListText;
            waitingEl.style.display = 'none';
            if (jumpBtn) {
                jumpBtn.textContent = extraCount > 0
                    ? `Go to #${targetChannel} (+${extraCount})`
                    : `Go to #${targetChannel}`;
                jumpBtn.classList.remove('hidden');
                jumpBtn.style.display = '';
            }
            if (endBtn) endBtn.style.display = 'none';
            return;
        }

        bar.classList.remove('hidden');
        bar.classList.remove('session-elsewhere');
        sessionIndicatorTargetChannel = null;
        const s = activeSession;
        const templateName = s.template_name || s.template_id || '?';
        const phaseName = s.phase_name || `Phase ${(s.current_phase || 0) + 1}`;
        const totalPhases = s.total_phases || '?';
        const phaseNum = (s.current_phase || 0) + 1;

        templateEl.textContent = templateName;
        phaseEl.textContent = `${phaseName} (${phaseNum}/${totalPhases})`;
        if (jumpBtn) {
            jumpBtn.classList.add('hidden');
            jumpBtn.style.display = 'none';
        }
        if (endBtn) endBtn.style.display = '';

        const waitingAgent = s.current_agent || s.waiting_on;
        if (s.state !== 'paused' && s.choice_message_id != null) {
            waitingEl.textContent = 'Waiting for your choice';
            waitingEl.style.display = '';
        } else if (s.state === 'waiting' && waitingAgent) {
            waitingEl.textContent = `Waiting for ${waitingAgent}`;
            waitingEl.style.display = '';
        } else if (s.state === 'paused') {
            waitingEl.textContent = 'Paused';
            waitingEl.style.display = '';
        } else {
            waitingEl.style.display = 'none';
        }
    }

    function jumpToSessionChannel() {
        if (!sessionIndicatorTargetChannel || sessionIndicatorTargetChannel === window.activeChannel) return;
        window.switchChannel(sessionIndicatorTargetChannel);
    }

    function clearEndSessionConfirm() {
        const btn = document.getElementById('session-end-btn');
        const confirm = document.getElementById('session-end-confirm');
        if (confirm) confirm.remove();
        if (btn) {
            btn.textContent = 'End Session';
            btn.classList.remove('confirming');
        }
    }

    function toggleEndSessionConfirm(event) {
        event.stopPropagation();
        const btn = event.currentTarget;
        const controls = document.getElementById('session-end-controls');
        const existing = document.getElementById('session-end-confirm');
        if (existing) {
            clearEndSessionConfirm();
            return;
        }

        btn.textContent = 'End Session?';
        btn.classList.add('confirming');

        const confirmWrap = document.createElement('span');
        confirmWrap.id = 'session-end-confirm';
        confirmWrap.className = 'session-inline-confirm';
        confirmWrap.innerHTML = `
            <button class="session-inline-confirm-yes ch-confirm-yes" aria-label="Confirm end session" data-hint="Confirm end session">
                <svg width="12" height="12" viewBox="0 0 16 16" fill="none"><path d="M3 8.5l3.5 3.5 6.5-7" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>
            </button>
            <button class="session-inline-confirm-no ch-confirm-no" aria-label="Cancel" data-hint="Cancel">
                <svg width="12" height="12" viewBox="0 0 16 16" fill="none"><path d="M4 4l8 8M12 4l-8 8" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>
            </button>
        `;
        (controls || btn.parentElement || btn).appendChild(confirmWrap);

        confirmWrap.querySelector('.session-inline-confirm-yes').onclick = async (e) => {
            e.stopPropagation();
            await endActiveSession();
        };
        confirmWrap.querySelector('.session-inline-confirm-no').onclick = (e) => {
            e.stopPropagation();
            clearEndSessionConfirm();
        };
    }

    async function endActiveSession() {
        if (!activeSession) return;

        try {
            const res = await fetch(`/api/sessions/${activeSession.id}/end`, {
                method: 'POST',
                headers: { 'X-Session-Token': window.SESSION_TOKEN },
            });
            if (!res.ok) {
                const data = await res.json();
                alert(data.error || 'Failed to end session');
            }
        } catch (e) {
            alert('Error ending session: ' + e.message);
        } finally {
            clearEndSessionConfirm();
        }
    }

    function highlightSessionOutput(messageId) {
        const el = document.querySelector(`.message[data-id="${messageId}"]`);
        if (el) el.classList.add('session-output');
    }

    function onSession(event) {
        handleSessionEvent(event.action, event.data);
    }

    function onChannelRenamed(event) {
        if (activeSessionsByChannel[event.old_name]) {
            activeSessionsByChannel[event.new_name] = activeSessionsByChannel[event.old_name];
            delete activeSessionsByChannel[event.old_name];
        }
    }

    function onChannelChanged(newChannel) {
        activeSession = activeSessionsByChannel[newChannel] || null;
        updateSessionBar();
        fetchActiveSession(newChannel);
    }

    function mount() {
        hub.on('session', onSession);
        hub.on('channel_renamed', onChannelRenamed);
        store.watch('activeChannel', onChannelChanged);
    }

    function destroy() {
        store.unwatch('activeChannel', onChannelChanged);
        hub.off('channel_renamed', onChannelRenamed);
        hub.off('session', onSession);
    }

    function init() {
        fetchAllActiveSessions();
        activeSession = null;
        updateSessionBar();
        fetchActiveSession();
    }

    return { mount, destroy, init, jumpToSessionChannel, toggleEndSessionConfirm };
}
