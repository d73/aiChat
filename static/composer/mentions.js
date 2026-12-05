export function createMentions({ state, orderedAgentEntries, updateSchedulePopoverState }) {
    let activeMentions = new Set();
    const _channelMentions = Object.create(null);

    // Sticky @-mention selection, remembered per channel in this browser only. Entries expire
    // after a day so a forgotten tag can't keep waking an agent.
    const MENTIONS_KEY = 'dchatroom-channel-mentions';
    const MENTIONS_TTL_MS = 24 * 60 * 60 * 1000;
    const _mentionTs = Object.create(null);  // channel -> last time its selection changed (ms)
    function loadChannelMentions() {
        try {
            const raw = JSON.parse(localStorage.getItem(MENTIONS_KEY) || '{}') || {};
            const now = Date.now();
            for (const [ch, v] of Object.entries(raw)) {
                if (!v || !Array.isArray(v.agents) || typeof v.ts !== 'number' || now - v.ts > MENTIONS_TTL_MS) continue;
                const agents = v.agents.filter(a => typeof a === 'string').slice(0, 50);
                if (!agents.length) continue;
                _channelMentions[ch] = agents;
                _mentionTs[ch] = v.ts;
            }
        } catch (e) {}
        activeMentions = new Set(_channelMentions[state.activeChannel] || []);
    }
    // Pass the channel whose selection just changed so its expiry restarts; omit when only migrating names.
    function persistMentions(changedChannel) {
        if (changedChannel) {
            _channelMentions[changedChannel] = changedChannel === state.activeChannel ? [...activeMentions] : (_channelMentions[changedChannel] || []);
            _mentionTs[changedChannel] = Date.now();
        }
        try {
            const out = Object.create(null);
            for (const [ch, arr] of Object.entries(_channelMentions)) {
                if (Array.isArray(arr) && arr.length) out[ch] = { agents: arr, ts: _mentionTs[ch] || Date.now() };
            }
            localStorage.setItem(MENTIONS_KEY, JSON.stringify(out));
        } catch (e) {}
    }

    function renameChannel(oldName, newName) {
        if (_channelMentions[oldName] !== undefined) {
            _channelMentions[newName] = _channelMentions[oldName];
            delete _channelMentions[oldName];
            if (_mentionTs[oldName] !== undefined) {
                _mentionTs[newName] = _mentionTs[oldName];
                delete _mentionTs[oldName];
            }
            persistMentions();
        }
    }

    function reconcileNames(currentName) {
        activeMentions = new Set([...activeMentions].map(currentName).filter(Boolean));
        let savedMentionsChanged = false;
        for (const [channel, mentions] of Object.entries(_channelMentions)) {
            const current = mentions.map(currentName).filter(Boolean);
            if (current.length !== mentions.length || current.some((name, index) => name !== mentions[index])) {
                _channelMentions[channel] = current;
                savedMentionsChanged = true;
            }
        }
        if (savedMentionsChanged) persistMentions();
    }

    function selectReplyTarget(resolved) {
        // Auto-activate mention chip for the replied-to sender, deactivate others
        if (resolved && state.agentConfig[resolved].state !== 'pending') {
            for (const btn of document.querySelectorAll('.mention-toggle')) {
                const agent = btn.dataset.agent;
                if (agent === resolved) {
                    activeMentions.add(agent);
                    btn.classList.add('active');
                } else {
                    activeMentions.delete(agent);
                    btn.classList.remove('active');
                }
            }
            persistMentions(state.activeChannel);
            syncMentionAllToggle();
        }
    }

    // --- Mention toggles ---

    let mentionRoles = {};
    const roleMentionGroups = new Map();

    // Called by switchChannel (channels.js) so the sticky @-tag toggles are
    // remembered per channel. Prevents carrying a tag (e.g. @codex from #bugfixing)
    // into a channel where you meant to tag someone else.
    function switchChannel(oldChannel, newChannel) {
        if (oldChannel) _channelMentions[oldChannel] = [...activeMentions];
        // Also drop agents that are no longer registered (remembered selections can outlive them).
        const known = state.agentConfigReady ? (n => n in state.agentConfig) : (() => true);
        activeMentions = new Set((_channelMentions[newChannel] || []).filter(known));
        // Reflect the swapped state on the toggle buttons
        for (const btn of document.querySelectorAll('.mention-toggle')) {
            btn.classList.toggle('active', activeMentions.has(btn.dataset.agent));
        }
        syncMentionAllToggle();
        if (typeof updateSchedulePopoverState === 'function') updateSchedulePopoverState();
    }

    // Agents that currently have a tag button (pending instances are excluded).
    function availableMentionAgents() {
        return Object.entries(state.agentConfig)
            .filter(([, cfg]) => cfg.state !== 'pending')
            .map(([name]) => name);
    }

    function syncMentionAllToggle() {
        const btn = document.getElementById('mention-all-toggle');
        if (btn) syncMentionGroup(btn, availableMentionAgents());
        for (const button of document.querySelectorAll('.mention-role-toggle')) {
            syncMentionGroup(button, [...roleMentionGroups.get(button.dataset.role).members]);
        }
    }

    function syncMentionGroup(btn, members) {
        const allOn = members.length > 0 && members.every(name => activeMentions.has(name));
        btn.classList.toggle('active', allOn);
        btn.setAttribute('aria-pressed', allOn ? 'true' : 'false');
    }

    function makeMentionGroup(container, label, title, getMembers) {
        // Group pills are shortcuts for individual toggles and never add a persistent @role token.
        const button = document.createElement('button');
        button.className = 'mention-all-toggle';
        button.type = 'button';
        button.textContent = label;
        button.title = title;
        button.onclick = () => {
            const members = getMembers();
            const allOn = members.every(name => activeMentions.has(name));
            for (const name of members) {
                if (allOn) activeMentions.delete(name);
                else activeMentions.add(name);
            }
            for (const btn of container.querySelectorAll('.mention-toggle')) {
                btn.classList.toggle('active', activeMentions.has(btn.dataset.agent));
            }
            persistMentions(state.activeChannel);
            syncMentionAllToggle();
            updateSchedulePopoverState();
        };
        return button;
    }

    function updateMentionRoles(status) {
        const next = Object.fromEntries(Object.entries(status)
            .map(([name, info]) => [name, info?.mention_roles ?? [info?.mention_role]])
            .map(([name, roles]) => [name, roles.filter(role => role?.[0])])
            .filter(([, roles]) => roles.length));
        if (JSON.stringify(next) === JSON.stringify(mentionRoles)) return;
        mentionRoles = next;
        buildRoleMentionToggles(document.getElementById('mention-toggles'));
    }

    function buildRoleMentionToggles(container) {
        const oldButtons = container.querySelectorAll('.mention-role-toggle');
        const focusedAlias = [...oldButtons].find(button => button === document.activeElement)?.dataset.role;
        for (const button of oldButtons) button.remove();
        roleMentionGroups.clear();
        for (const [name, cfg] of orderedAgentEntries()) {
            if (cfg.state === 'pending') continue;
            for (const [alias, label] of mentionRoles[name] || []) {
                if (!roleMentionGroups.has(alias)) roleMentionGroups.set(alias, { label, members: new Set() });
                roleMentionGroups.get(alias).members.add(name);
            }
        }

        const firstIndividual = container.querySelectorAll('.mention-toggle')[0] || null;
        const aliases = [...roleMentionGroups.keys()];
        const custom = aliases.filter(alias => alias !== 'leaders' && alias !== 'workers').sort();
        let focusTarget;
        for (const alias of ['leaders', 'workers', ...custom]) {
            const group = roleMentionGroups.get(alias);
            if (!group) continue;
            const members = [...group.members];
            const handles = members.map(name => '@' + name).join(', ');
            const button = makeMentionGroup(container, group.label, `${group.label}: ${handles}`, () => members);
            button.classList.add('mention-role-toggle');
            button.dataset.role = alias;
            syncMentionGroup(button, members);
            container.insertBefore(button, firstIndividual);
            if (alias === focusedAlias) focusTarget = button;
        }
        if (focusedAlias) {
            (focusTarget || document.getElementById('mention-all-toggle') || document.getElementById('input'))?.focus();
        }
    }

    function buildMentionToggles() {
        const container = document.getElementById('mention-toggles');
        container.innerHTML = '';

        // Prune stale mentions for agents no longer in config. Skip until the agent list has
        // arrived, otherwise an empty config would wipe every remembered selection.
        if (state.agentConfigReady) {
            for (const name of activeMentions) {
                if (!(name in state.agentConfig)) activeMentions.delete(name);
            }
        }
        if (state.agentConfigReady) {
            let pruned = false;
            for (const ch of Object.keys(_channelMentions)) {
                const kept = (_channelMentions[ch] || []).filter(name => name in state.agentConfig);
                if (kept.length !== (_channelMentions[ch] || []).length) {
                    _channelMentions[ch] = kept;
                    pruned = true;
                }
            }
            if (pruned) persistMentions();
        }

        if (availableMentionAgents().length > 0) {
            const allBtn = makeMentionGroup(container, '@all', 'Select or deselect all agents', availableMentionAgents);
            allBtn.id = 'mention-all-toggle';
            container.appendChild(allBtn);
        }

        for (const [name, cfg] of orderedAgentEntries()) {
            if (cfg.state === 'pending') continue;  // skip pending instances
            const btn = document.createElement('button');
            btn.className = 'mention-toggle';
            btn.type = 'button';
            btn.dataset.agent = name;
            btn.textContent = `@${cfg.label || name}`;
            btn.title = `@${name} — double-click to select only this agent`;
            if (cfg.identity_id) {
                btn.dataset.reorderable = '';
                btn.title += ' · Drag to reorder or press Alt+Shift+Left/Right';
                btn.setAttribute('aria-keyshortcuts', 'Alt+Shift+ArrowLeft Alt+Shift+ArrowRight');
            }
            btn.style.setProperty('--agent-color', state.colorOverrides[name] || cfg.color);
            // Restore active state for mentions that survived the rebuild
            if (activeMentions.has(name)) {
                btn.classList.add('active');
            }
            btn.onclick = () => {
                if (activeMentions.has(name)) {
                    activeMentions.delete(name);
                    btn.classList.remove('active');
                } else {
                    activeMentions.add(name);
                    btn.classList.add('active');
                }
                persistMentions(state.activeChannel);
                syncMentionAllToggle();
                updateSchedulePopoverState();
            };
            btn.ondblclick = () => {
                activeMentions.clear();
                activeMentions.add(name);
                for (const toggle of container.querySelectorAll('.mention-toggle')) {
                    toggle.classList.toggle('active', toggle.dataset.agent === name);
                }
                persistMentions(state.activeChannel);
                syncMentionAllToggle();
                updateSchedulePopoverState();
            };
            container.appendChild(btn);
        }
        buildRoleMentionToggles(container);
        syncMentionAllToggle();
    }

    loadChannelMentions();
    return { get activeMentions() { return activeMentions; }, renameChannel, reconcileNames,
        switchChannel, selectReplyTarget, buildMentionToggles, updateMentionRoles };
}
