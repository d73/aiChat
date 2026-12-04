export const SLASH_COMMANDS = [
    { cmd: '/ping', desc: 'Check an agent or all agents — tag a target (e.g. /ping @claude)', needsMention: true },
    { cmd: '/status', desc: 'One-line agent status — tag a target (e.g. /status @all)', needsMention: true },
    { cmd: '/summary', desc: 'Summarize recent messages — tag an agent (e.g. /summary @claude)', needsMention: true },
    { cmd: '/summarise', desc: 'Summarize recent messages — tag an agent (e.g. /summarise @claude)', needsMention: true, hidden: true },
    { cmd: '/continue', desc: 'Resume after loop guard pauses' },
    { cmd: '/clear', desc: 'Clear messages in current channel' },
];

export function createMenus({ orderedAgentEntries, escapeHtml, restartVoiceAfterEdit, sendMessage, rememberMention }) {
    // --- Slash command menu ---

    function showSlashHint(text) {
        const input = document.getElementById('input');
        if (!input) return;
        const original = input.placeholder;
        input.placeholder = text;
        input.classList.add('slash-hint-active');
        setTimeout(() => {
            input.placeholder = original;
            input.classList.remove('slash-hint-active');
        }, 3000);
    }

    let slashMenuIndex = 0;
    let slashMenuVisible = false;
    let mentionMenuIndex = 0;
    let mentionMenuVisible = false;
    let mentionMenuStart = -1;  // cursor position of the '@'

    function updateSlashMenu(text) {
        const menu = document.getElementById('slash-menu');
        if (!text.startsWith('/') || text.includes(' ')) {
            menu.classList.add('hidden');
            slashMenuVisible = false;
            return;
        }

        const query = text.toLowerCase();
        const matches = SLASH_COMMANDS.filter(c => !c.hidden && c.cmd.startsWith(query));

        if (matches.length === 0 || (matches.length === 1 && matches[0].cmd === query)) {
            menu.classList.add('hidden');
            slashMenuVisible = false;
            return;
        }

        menu.innerHTML = '';
        slashMenuIndex = Math.min(slashMenuIndex, matches.length - 1);

        matches.forEach((item, i) => {
            const row = document.createElement('div');
            row.className = 'slash-item' + (i === slashMenuIndex ? ' active' : '');
            row.innerHTML = `<span class="slash-cmd">${escapeHtml(item.cmd)}</span><span class="slash-desc">${escapeHtml(item.desc)}</span>`;
            row.addEventListener('mousedown', (e) => {
                e.preventDefault();
                selectSlashCommand(item.cmd);
            });
            row.addEventListener('mouseenter', () => {
                slashMenuIndex = i;
                menu.querySelectorAll('.slash-item').forEach((el, j) => el.classList.toggle('active', j === i));
            });
            menu.appendChild(row);
        });

        menu.classList.remove('hidden');
        slashMenuVisible = true;
    }

    function selectSlashCommand(cmd) {
        const input = document.getElementById('input');
        input.value = cmd;
        restartVoiceAfterEdit();
        input.focus();
        document.getElementById('slash-menu').classList.add('hidden');
        slashMenuVisible = false;
    }

    // --- Mention autocomplete ---

    function getMentionCandidates() {
        // Build the list from registered agents and the broadcast option.
        const candidates = [{ name: 'all', label: 'all', color: 'var(--accent)' }];
        for (const [name, cfg] of orderedAgentEntries()) {
            if (cfg.state === 'pending') continue;
            candidates.push({ name, label: cfg.label || name, color: cfg.color });
        }
        return candidates;
    }

    function hideMentionMenu() {
        document.getElementById('mention-menu').classList.add('hidden');
        document.getElementById('input').removeAttribute('aria-activedescendant');
        mentionMenuVisible = false;
    }

    function setActiveMention(menu, index) {
        mentionMenuIndex = index;
        Array.from(menu.children).forEach((option, i) => {
            option.classList.toggle('active', i === index);
            option.setAttribute('aria-selected', String(i === index));
        });
        const active = menu.children[index];
        document.getElementById('input').setAttribute('aria-activedescendant', active.id);
        return active;
    }

    function updateMentionMenu(activeName) {
        const menu = document.getElementById('mention-menu');
        const input = document.getElementById('input');
        const text = input.value;
        const cursor = input.selectionStart;

        // Don't show if slash menu is active
        if (slashMenuVisible) {
            hideMentionMenu();
            return;
        }

        // Find the '@' before cursor that starts this mention
        let atPos = -1;
        for (let i = cursor - 1; i >= 0; i--) {
            if (text[i] === '@') { atPos = i; break; }
            // Allow spaces when matching a multi-word display label.
            if (!/[\w\-\s]/.test(text[i])) break;
            // Optimization: don't look back more than 30 chars
            if (cursor - i > 30) break;
        }

        if (atPos < 0 || (atPos > 0 && /\w/.test(text[atPos - 1]))) {
            // No @ found, or @ is mid-word (e.g. email)
            hideMentionMenu();
            return;
        }

        const query = text.slice(atPos + 1, cursor).toLowerCase();
        mentionMenuStart = atPos;

        const candidates = getMentionCandidates();
        const matches = candidates.filter(c =>
            c.name.toLowerCase().includes(query) || c.label.toLowerCase().includes(query)
        );

        if (matches.length === 0) {
            hideMentionMenu();
            return;
        }

        menu.innerHTML = '';
        const activeIndex = matches.findIndex(item => item.name === activeName);
        mentionMenuIndex = activeIndex < 0 ? Math.min(mentionMenuIndex, matches.length - 1) : activeIndex;

        matches.forEach((item, i) => {
            const row = document.createElement('div');
            row.className = 'mention-item';
            row.id = 'composer-mention-option-' + i;
            row.setAttribute('role', 'option');
            row.dataset.name = item.name;
            row.innerHTML = `<span class="mention-dot" style="background: ${item.color}"></span><span class="mention-name">${escapeHtml(item.label)}</span>`;
            row.addEventListener('mousedown', (e) => {
                e.preventDefault();
                selectMention(item.name);
            });
            row.addEventListener('mouseenter', () => setActiveMention(menu, [...menu.children].indexOf(row)));
            menu.appendChild(row);
        });

        menu.classList.remove('hidden');
        mentionMenuVisible = true;
        setActiveMention(menu, mentionMenuIndex);
    }

    function refreshMentionOrder(rosterChanged) {
        if (!mentionMenuVisible) return;
        const menu = document.getElementById('mention-menu');
        const active = menu.children[mentionMenuIndex];
        if (rosterChanged) {
            updateMentionMenu(active?.dataset.name);
            return;
        }
        // Keep the live option and aria-activedescendant during an order-only update.
        window.reorderAgentChildren(menu, row => row.dataset.name);
        mentionMenuIndex = [...menu.children].indexOf(active);
    }

    function selectMention(name) {
        const input = document.getElementById('input');
        rememberMention(name);
        const text = input.value;
        const cursor = input.selectionStart;
        // Replace from @ to cursor with @name + space
        const before = text.slice(0, mentionMenuStart);
        const after = text.slice(cursor);
        const mention = `@${name} `;
        input.value = before + mention + after;
        restartVoiceAfterEdit();
        const newPos = mentionMenuStart + mention.length;
        input.setSelectionRange(newPos, newPos);
        input.focus();
        hideMentionMenu();
    }

    function handleMenuKey(e) {
        if (mentionMenuVisible) {
            const menu = document.getElementById('mention-menu');
            const items = menu.querySelectorAll('.mention-item');
            if (e.key === 'ArrowUp') {
                e.preventDefault();
                const nextIndex = (mentionMenuIndex - 1 + items.length) % items.length;
                setActiveMention(menu, nextIndex).scrollIntoView({ block: 'nearest' });
                return true;
            }
            if (e.key === 'ArrowDown') {
                e.preventDefault();
                const nextIndex = (mentionMenuIndex + 1) % items.length;
                setActiveMention(menu, nextIndex).scrollIntoView({ block: 'nearest' });
                return true;
            }
            if (e.key === 'Tab' || (e.key === 'Enter' && !e.shiftKey)) {
                e.preventDefault();
                const active = items[mentionMenuIndex];
                if (active) {
                    selectMention(active.dataset.name);
                }
                return true;
            }
            if (e.key === 'Escape') {
                e.preventDefault();
                hideMentionMenu();
                return true;
            }
        }
        if (slashMenuVisible) {
            const menu = document.getElementById('slash-menu');
            const items = menu.querySelectorAll('.slash-item');
            if (e.key === 'ArrowUp') {
                e.preventDefault();
                slashMenuIndex = (slashMenuIndex - 1 + items.length) % items.length;
                items.forEach((el, i) => el.classList.toggle('active', i === slashMenuIndex));
                return true;
            }
            if (e.key === 'ArrowDown') {
                e.preventDefault();
                slashMenuIndex = (slashMenuIndex + 1) % items.length;
                items.forEach((el, i) => el.classList.toggle('active', i === slashMenuIndex));
                return true;
            }
            if (e.key === 'Tab' || (e.key === 'Enter' && !e.shiftKey)) {
                e.preventDefault();
                const active = items[slashMenuIndex];
                if (active) selectSlashCommand(active.querySelector('.slash-cmd').textContent);
                if (e.key === 'Enter') sendMessage();
                return true;
            }
            if (e.key === 'Escape') {
                menu.classList.add('hidden');
                slashMenuVisible = false;
                return true;
            }
        }
        return false;
    }

    return { showSlashHint, updateSlashMenu, updateMentionMenu, refreshMentionOrder, getMentionCandidates, handleMenuKey };
}
