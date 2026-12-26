/* Only visible handles in the current draft can select recipients. */
export function draftRecipients(text) {
    const targets = new Set();
    const prompt = text.replace(/(`+)[\s\S]*?\1|(?<![\p{L}\p{N}_])@([\p{L}\p{N}_-]+)/gu, (token, code, name) => {
        if (code) return token;
        targets.add(name.toLowerCase());
        return '';
    });
    return { targets, prompt: prompt.trim() };
}

export function hasRecipient(text, members, groups = new Map()) {
    const { targets } = draftRecipients(text);
    return members.length > 0 && (targets.has('all') || targets.has('both') ||
        members.some(name => targets.has(name.toLowerCase())) ||
        [...targets].some(name => groups.get(name)?.members.length));
}

export function editRecipients(text, changes) {
    const present = new Set();
    const body = text.replace(/(`+)[\s\S]*?\1|(?<![\p{L}\p{N}_])@([\p{L}\p{N}_-]+) ?/gu, (token, code, name) => {
        if (code) return token;
        const key = name.toLowerCase();
        if (changes.get(key) === false || (changes.get(key) && present.has(key))) return '';
        present.add(key);
        return token;
    });
    const missing = [...changes].filter(([name, on]) => on && !present.has(name));
    return missing.map(([name]) => '@' + name + ' ').join('') + body;
}

export function replyRecipients(config, resolved, handle, base, originalText, groups = new Map()) {
    const targets = originalText === undefined ? new Set(resolved ? [resolved] : []) : draftRecipients(originalText).targets;
    for (const alias of [...targets]) {
        if (originalText === undefined || Object.hasOwn(config, alias)) continue;
        const group = groups.get(alias === 'all' || alias === 'both' ? null : alias);
        for (const member of group?.members || []) targets.add(member);
    }
    if (!resolved && handle && base && config[handle]?.base === base) targets.add(handle);
    const changes = new Map([['all', false], ['both', false]]);
    for (const [name, cfg] of Object.entries(config)) {
        if (cfg.state !== 'pending') changes.set(name, targets.has(name));
    }
    return changes;
}

export function renameRecipients(text, currentName) {
    return text.replace(/(`+)[\s\S]*?\1|@([\p{L}\p{N}_-]+)/gu, (token, code, name) => {
        if (code) return token;
        const current = currentName(name.toLowerCase());
        return current && current !== name.toLowerCase() ? '@' + current : token;
    });
}

export function createMentions({ state, orderedAgentEntries, updateSendButton }) {
    let roles = {};
    let groups = new Map();
    let open;
    const input = () => document.getElementById('input');
    const row = () => document.getElementById('mention-toggles');
    const picker = document.createElement('div');
    picker.id = 'recipient-picker';
    picker.hidden = true;
    picker.setAttribute('role', 'dialog');
    const grid = document.createElement('div');
    grid.className = 'recipient-grid';
    const trigger = document.getElementById('recipient-trigger');
    let anchor;
    picker.append(grid);
    document.body.append(picker);

    function close() {
        anchor?.setAttribute('aria-expanded', 'false');
        anchor = null;
        open = null;
        picker.hidden = true;
    }

    function position() {
        if (!open) return;
        const rect = anchor.getBoundingClientRect();
        if (!rect.width) return close();
        picker.style.left = Math.max(8, Math.min(rect.left, innerWidth - picker.offsetWidth - 8)) + 'px';
        const above = rect.top >= innerHeight - rect.bottom;
        picker.style.maxHeight = Math.max(0, (above ? rect.top : innerHeight - rect.bottom) - 18) + 'px';
        picker.style.top = above ? 'auto' : rect.bottom + 8 + 'px';
        picker.style.bottom = above ? innerHeight - rect.top + 8 + 'px' : 'auto';
    }

    let retained = '';

    function afterSend(text) {
        const targets = text.startsWith('/') ? [] : [...draftRecipients(text).targets];
        retained = targets.filter(name => groups.get(null)?.members.includes(name))
            .map(name => '@' + name + ' ').join('');
        input().value = retained;
    }

    function switchChannel() {
        close();
        if (retained && input().value === retained) {
            input().value = '';
            input().dispatchEvent(new Event('input', { bubbles: true }));
        }
        retained = '';
    }

    function sync() {
        if (input().value !== retained) retained = '';
        const { targets } = draftRecipients(input().value);
        for (const group of groups.values()) {
            const count = group.members.filter(name => targets.has(name)).length;
            const full = count === group.members.length;
            for (const button of [group.button, group.pickerButton]) {
                if (!button) continue;
                button.classList.toggle('active', full);
                button.setAttribute('aria-pressed', full ? 'true' : count ? 'mixed' : 'false');
            }
        }
        if (!open) return;
        for (const pill of grid.querySelectorAll('[data-agent]')) {
            const selected = targets.has(pill.dataset.agent);
            pill.classList.toggle('active', selected);
            pill.setAttribute('aria-pressed', String(selected));
        }
        position();
    }

    function change(changes) {
        const field = input();
        field.value = editRecipients(field.value, changes);
        field.dispatchEvent(new Event('input', { bubbles: true }));
    }

    function toggleGroup(group) {
        const { targets } = draftRecipients(input().value);
        const select = !group.members.every(name => targets.has(name));
        change(new Map(group.members.map(name => [name, select])));
    }

    function bindPress(button, hold, click) {
        let holdTimer;
        let held = false;
        button.onpointerdown = event => {
            if (!event.isPrimary || event.button !== 0) return;
            held = false;
            clearTimeout(holdTimer);
            holdTimer = setTimeout(() => {
                if (!button.isConnected || button.closest('[hidden]')) return;
                held = true;
                hold();
                input().focus();
            }, 500);
        };
        button.onpointerup = button.onpointercancel = button.onpointerleave = () => clearTimeout(holdTimer);
        button.onclick = event => {
            if (held && event.detail) return;
            click();
        };
    }

    function show(group, source = group.button) {
        close();
        open = group;
        anchor = source;
        anchor.setAttribute('aria-expanded', 'true');
        picker.setAttribute('aria-label', group.label);
        grid.replaceChildren();
        const entries = new Map(orderedAgentEntries());
        function addAgent(name) {
            const cfg = entries.get(name);
            const pill = document.createElement('button');
            pill.type = 'button';
            pill.className = 'mention-toggle';
            pill.dataset.agent = name;
            pill.textContent = cfg.label || name;
            pill.setAttribute('aria-label', pill.textContent);
            pill.title = '@' + name;
            pill.style.setProperty('--agent-color', state.colorOverrides[name] || cfg.color);
            bindPress(pill, () => selectReplyTarget(name), () => {
                change(new Map([[name, !draftRecipients(input().value).targets.has(name)]]));
            });
            grid.append(pill);
        }
        function addGroup(item) {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'mention-all-toggle';
            button.textContent = item.label;
            button.setAttribute('aria-label', item.label);
            button.onclick = () => toggleGroup(item);
            item.pickerButton = button;
            const heading = document.createElement('div');
            heading.className = 'recipient-heading';
            heading.append(button);
            grid.append(heading);
        }
        addGroup(group);
        const remaining = new Set(group.members);
        if (!group.alias) {
            const sections = [...groups.values()].filter(item => item.alias)
                .sort((a, b) => a.label.localeCompare(b.label));
            for (const section of sections) {
                addGroup(section);
                for (const name of section.members) {
                    remaining.delete(name);
                    addAgent(name);
                }
            }
            if (sections.length && remaining.size) {
                const label = document.createElement('span');
                label.className = 'recipient-heading';
                label.textContent = 'Ungrouped';
                grid.append(label);
            }
        }
        remaining.forEach(addAgent);
        picker.hidden = false;
        sync();
        grid.querySelector('button')?.focus({ preventScroll: true });
    }

    trigger.onclick = () => {
        if (anchor === trigger) close();
        else if (groups.has(null)) show(groups.get(null), trigger);
    };
    document.addEventListener('pointerdown', event => {
        if (open && !picker.contains(event.target) && !anchor.contains(event.target)) close();
    });
    document.addEventListener('keydown', event => {
        if (!open || event.key !== 'Escape') return;
        event.preventDefault();
        event.stopPropagation();
        anchor.focus();
        close();
    }, true);
    window.addEventListener('resize', position);
    row().addEventListener('scroll', position);

    function buildMentionToggles() {
        const previous = open;
        const fromTrigger = anchor === trigger;
        const focus = document.activeElement;
        close();
        groups = new Map();
        const all = { label: 'All', members: [] };
        for (const [name, cfg] of orderedAgentEntries()) {
            if (cfg.state === 'pending') continue;
            if (!all.members.length) groups.set(null, all);
            all.members.push(name);
            const [alias, label] = roles[name] || [];
            if (!alias) continue;
            if (!groups.has(alias)) groups.set(alias, { label, members: [] });
            groups.get(alias).members.push(name);
        }
        trigger.disabled = !all.members.length;
        row().replaceChildren();
        for (const [alias, group] of groups) {
            const button = document.createElement('button');
            group.button = button;
            button.textContent = group.label;
            group.alias = alias;
            button.type = 'button';
            button.className = 'mention-all-toggle';
            if (alias) {
                button.classList.add('mention-role-toggle');
                button.dataset.role = alias;
            } else button.id = 'mention-all-toggle';
            button.setAttribute('aria-haspopup', 'dialog');
            button.setAttribute('aria-expanded', 'false');
            button.setAttribute('aria-controls', picker.id);
            button.dataset.hint = group.label + ': ' + group.members.map(name => '@' + name).join(', ');
            bindPress(button, () => {
                close();
                toggleGroup(group);
            }, () => {
                if (open === group) close();
                else show(group);
            });
            row().append(button);
            if (focus?.id === button.id && (button.id || focus.dataset.role === alias)) button.focus();
        }
        updateSendButton();
        if (previous && groups.has(previous.alias)) show(groups.get(previous.alias), fromTrigger ? trigger : undefined);
    }

    function updateMentionRoles(status) {
        const next = Object.fromEntries(Object.entries(status).filter(([, info]) => info?.profile_group)
            .map(([name, info]) => [name, info.profile_group]));
        if (JSON.stringify(next) === JSON.stringify(roles)) return;
        roles = next;
        buildMentionToggles();
    }

    function selectReplyTarget(resolved, handle, base, originalText) {
        close();
        const changes = replyRecipients(state.agentConfig, resolved, handle, base, originalText, groups);
        for (const alias of groups.keys()) {
            if (alias && !changes.has(alias)) changes.set(alias, false);
        }
        change(changes);
    }

    function reconcileNames(currentName) {
        const field = input();
        const updated = renameRecipients(field.value, currentName);
        if (updated !== field.value) field.value = updated;
    }

    return { draftRecipients, sync,
        addressed: text => hasRecipient(text, groups.get(null)?.members || [], groups), reconcileNames, switchChannel, afterSend,
        isRetained: () => !!retained && input().value === retained,
        selectReplyTarget, buildMentionToggles, updateMentionRoles };
}
