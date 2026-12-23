// --- Keyboard shortcuts ---

function setupKeyboardShortcuts() {
    document.addEventListener('keydown', (e) => {
        const modal = document.getElementById('image-modal');
        const modalOpen = modal && !modal.classList.contains('hidden');

        if (e.key === 'Escape') {
            if (e.defaultPrevented || e.isComposing || e.repeat || _helpOpen) return;
            const deleteJobModal = document.getElementById('delete-job-modal');
            if (deleteJobModal && !deleteJobModal.classList.contains('hidden')) { closeDeleteJobModal(); return; }
            if (modalOpen) { closeImageModal(); return; }
            if (Jobs.handleEscape()) { e.preventDefault(); return; }
            if (composer.replies.replyingTo) { composer.replies.cancelReply(); }
        }
        if (modalOpen && e.key === 'ArrowLeft') { e.preventDefault(); modalPrev(e); }
        if (modalOpen && e.key === 'ArrowRight') { e.preventDefault(); modalNext(e); }

    });
}

// --- Clipboard ---

function copySelectedText(text) {
    if (typeof document.execCommand !== 'function') return false;
    const focused = document.activeElement;
    const selection = document.getSelection();
    const ranges = Array.from({ length: selection?.rangeCount || 0 }, (_, index) => selection.getRangeAt(index));
    const input = document.createElement('textarea');
    input.value = text;
    input.readOnly = true;
    input.tabIndex = -1;
    input.setAttribute('aria-hidden', 'true');
    input.style.position = 'fixed';
    input.style.top = '0';
    input.style.left = '-9999px';
    document.body.appendChild(input);
    try {
        input.select();
        return document.execCommand('copy');
    } catch {
        return false;
    } finally {
        input.remove();
        if (focused?.isConnected) focused.focus({ preventScroll: true });
        if (ranges.length) {
            selection.removeAllRanges();
            ranges.forEach(range => selection.addRange(range));
        }
    }
}

async function writePlainTextClipboard(text) {
    const clipboard = navigator.clipboard;
    if (clipboard?.writeText) {
        try {
            await clipboard.writeText(text);
            return true;
        } catch {
            // The selection-based fallback can still succeed.
        }
    }
    return copySelectedText(text);
}

async function writeMessageClipboard(markdown, html) {
    const clipboard = navigator.clipboard;
    if (clipboard?.write && typeof ClipboardItem === 'function') {
        try {
            await clipboard.write([new ClipboardItem({
                'text/html': new Blob([html], { type: 'text/html' }),
                'text/plain': new Blob([markdown], { type: 'text/plain' }),
            })]);
            return true;
        } catch {
            // Some browsers allow plain text even when they reject HTML.
        }
    }
    return writePlainTextClipboard(markdown);
}

async function copyMessage(msgId, event) {
    if (event) event.stopPropagation();
    const el = document.querySelector(`.message[data-id="${msgId}"]`);
    if (el) await copyMessageContent(el, '.msg-text');
}

async function copyMessageContent(el, selector) {
    const msgText = el.querySelector(selector);
    const html = msgText?.innerHTML || '';
    const markdown = el.dataset.rawText || msgText?.innerText || '';
    if (!await writeMessageClipboard(markdown, html)) {
        showToast('Could not copy message.', 'error');
        return;
    }
    const button = el.querySelector('.bubble-copy');
    if (button) {
        button.classList.add('copied');
        setTimeout(() => button.classList.remove('copied'), 1500);
    }
}

// --- Todos ---

function todoToggle(msgId) {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    ws.send(JSON.stringify({ type: 'todo_toggle', id: msgId }));
}

function todoRemove(msgId) {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    ws.send(JSON.stringify({ type: 'todo_remove', id: msgId }));
}

function updateTodoState(msgId, status) {
    const el = document.querySelector(`.message[data-id="${msgId}"]`);
    if (el) {
        el.classList.remove('msg-todo', 'msg-todo-todo', 'msg-todo-done');

        if (status === 'todo') {
            el.classList.add('msg-todo', 'msg-todo-todo');
        } else if (status === 'done') {
            el.classList.add('msg-todo', 'msg-todo-done');
        }
    }

    // Update panel if open
    const panel = document.getElementById('pins-panel');
    if (panel && !panel.classList.contains('hidden')) renderTodosPanel();
}

// --- Delete mode ---

let deleteMode = false;
let deleteSelected = new Set();
let deleteDragging = false;
let deleteReturnFocus;

function deleteClick(msgId, event) {
    event.stopPropagation();
    enterDeleteMode(msgId);
}

function enterDeleteMode(initialId) {
    if (deleteMode || activeChannel === 'system') return;
    deleteMode = true;
    deleteReturnFocus = document.activeElement;
    deleteSelected.clear();
    if (initialId != null) deleteSelected.add(initialId);

    const messages = document.getElementById('messages');
    // Keep hover-only role labels from resizing headers as the pointer crosses rows.
    messages.querySelector('.message:hover')?.classList.add('delete-origin');
    messages.classList.add('delete-mode');
    addDeleteTargets();
    deleteObserver.observe(messages, { childList: true, subtree: true });

    const footer = document.getElementById('chat-composer');
    const bar = document.createElement('div');
    bar.id = 'delete-bar';
    bar.innerHTML = `<div role="group" aria-label="Delete messages">
        <span class="delete-bar-count" aria-live="polite"></span>
        <button class="delete-bar-cancel" type="button">Cancel</button>
        <button class="delete-bar-confirm" type="button">Delete</button>
    </div>`;
    bar.querySelector('.delete-bar-cancel').onclick = exitDeleteMode;
    bar.querySelector('.delete-bar-confirm').onclick = confirmDelete;
    footer.append(bar);
    updateDeleteBar();
    bar.querySelector('.delete-bar-cancel').focus({ preventScroll: true });
}

// Messages can arrive or be replaced while selection is open.
const deleteObserver = new MutationObserver(records => {
    if (records.some(record => [...record.addedNodes].some(node =>
        node.nodeType === 1 && !node.classList.contains('delete-target')))) {
        addDeleteTargets();
        updateDeleteBar();
    }
});

function addDeleteTargets() {
    const messages = document.getElementById('messages');
    for (const row of messages.querySelectorAll('.message[data-id], .job-group')) {
        const group = row.classList.contains('job-group');
        if (row.matches('.join-msg, .summary-msg, .system-msg:not(.session-banner,.session-draft-card,.job-breadcrumb)')) continue;
        const host = row.querySelector(group ? ':scope > .job-group-summary' : ':scope > .chat-bubble') || row;
        const existing = host.querySelector(':scope > .delete-target');
        if (existing?.messageIds) continue;
        existing?.remove(); // Group summaries can be rebuilt from their HTML.
        const target = document.createElement('button');
        target.type = 'button';
        target.className = 'delete-target';
        target.setAttribute('aria-label', group ? 'Select Job messages' : 'Select message ' + row.dataset.id);
        target.messageIds = () => group
            ? [...row.querySelectorAll('.job-breadcrumb[data-id]')].map(child => Number(child.dataset.id))
            : [Number(row.dataset.id)];
        function select(force) {
            const ids = target.messageIds();
            const remove = !force && ids.every(id => deleteSelected.has(id));
            for (const id of ids) {
                if (remove) deleteSelected.delete(id);
                else deleteSelected.add(id);
            }
            updateDeleteBar();
        }
        target.onmousedown = event => {
            if (event.button !== 0) return;
            event.preventDefault();
            event.stopPropagation();
            select(false);
            deleteDragging = true;
        };
        target.onmouseenter = () => { if (deleteDragging) select(true); };
        target.onclick = event => {
            event.stopPropagation();
            if (event.detail === 0) select(false); // Keyboard and assistive activation.
        };
        host.append(target);
    }
}

function updateDeleteBar() {
    for (const target of document.querySelectorAll('#messages .delete-target')) {
        const ids = target.messageIds();
        target.setAttribute('aria-pressed', String(ids.length > 0 && ids.every(id => deleteSelected.has(id))));
    }
    const count = deleteSelected.size;
    document.querySelector('.delete-bar-count').textContent = count + ' selected';
    const btn = document.querySelector('.delete-bar-confirm');
    btn.textContent = count ? 'Delete (' + count + ')' : 'Delete';
    btn.disabled = !count;
}

function confirmDelete() {
    if (!ws || deleteSelected.size === 0) return;
    ws.send(JSON.stringify({ type: 'delete', ids: [...deleteSelected] }));
    exitDeleteMode();
}

function exitDeleteMode() {
    deleteMode = false;
    deleteSelected.clear();
    stopDeleteDrag();
    deleteObserver.disconnect();
    const messages = document.getElementById('messages');
    messages.classList.remove('delete-mode');
    messages.querySelector('.delete-origin')?.classList.remove('delete-origin');
    messages.querySelectorAll('.delete-target').forEach(target => target.remove());
    document.getElementById('delete-bar')?.remove();
    deleteReturnFocus?.focus({ preventScroll: true });
    deleteReturnFocus = null;
}

// Auto-scroll while dragging near edges
let deleteScrollInterval = null;
document.addEventListener('mousemove', (e) => {
    if (!deleteDragging) return;
    const timeline = document.getElementById('timeline');
    const rect = timeline.getBoundingClientRect();
    const edgeZone = 60;

    if (e.clientY < rect.top + edgeZone) {
        // Near top — scroll up
        if (!deleteScrollInterval) {
            deleteScrollInterval = setInterval(() => timeline.scrollTop -= 8, 16);
        }
    } else if (e.clientY > rect.bottom - edgeZone) {
        // Near bottom — scroll down
        if (!deleteScrollInterval) {
            deleteScrollInterval = setInterval(() => timeline.scrollTop += 8, 16);
        }
    } else if (deleteScrollInterval) {
        clearInterval(deleteScrollInterval);
        deleteScrollInterval = null;
    }
});

// Stop drag on mouseup
function stopDeleteDrag() {
    deleteDragging = false;
    if (deleteScrollInterval) {
        clearInterval(deleteScrollInterval);
        deleteScrollInterval = null;
    }
}
document.addEventListener('mouseup', stopDeleteDrag);
window.addEventListener('blur', stopDeleteDrag);
document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && deleteMode) {
        e.preventDefault();
        exitDeleteMode();
    }
});

function handleDeleteBroadcast(ids) {
    let systemChanged = false;
    for (const id of ids) {
        const el = document.querySelector(`.message[data-id="${id}"]`);
        if (el?.dataset.channel === 'system') systemChanged = true;
        if (el) el.remove();
        // Clean from todos
        delete todos[id];
    }
    if (systemChanged) window.SystemChannel.groupRegistrations(document.getElementById('messages'), activeChannel === 'system');
    if (activeChannel === 'system') window.SystemChannel.applyFilter();
    // Refresh todos panel if open
    const panel = document.getElementById('pins-panel');
    if (panel && !panel.classList.contains('hidden')) renderTodosPanel();
}

function togglePinsPanel(options) {
    toggleSidePanel('pins', renderTodosPanel, options);
}

function renderTodosPanel() {
    const list = document.getElementById('pins-list');
    list.innerHTML = '';

    const todoIds = Object.keys(todos);
    if (todoIds.length === 0) {
        list.innerHTML = '<div class="pins-empty">No pinned messages</div>';
        return;
    }

    // Chronological order (by message ID)
    const sorted = todoIds.map(Number).sort((a, b) => a - b);

    for (const id of sorted) {
        const status = todos[id];
        const summary = todoSummaries[id];
        const el = document.querySelector(`.message[data-id="${id}"]`);
        if (!summary && !el) continue;

        const time = summary?.time || el?.querySelector('.msg-time')?.textContent || '';
        const sender = (summary?.sender || el?.querySelector('.msg-sender')?.textContent || '').trim();
        const text = summary?.text || el?.querySelector('.msg-text')?.textContent || '';
        const senderColor = el?.querySelector('.msg-sender')?.style.color
            || (sender ? getColor(summary || sender) : 'var(--text)');
        const msgChannel = summary?.channel || el?.dataset.channel || 'general';

        const item = document.createElement('div');
        item.className = `todo-item ${status === 'done' ? 'todo-done' : ''}`;

        const check = status === 'done' ? '&#10003;' : '&#9675;';
        const checkClass = status === 'done' ? 'todo-check done' : 'todo-check';

        item.innerHTML = `<button class="${checkClass}" onclick="todoToggle(${id})">${check}</button><span class="msg-time" style="color:var(--accent);font-weight:600;margin-right:4px">#${escapeHtml(msgChannel)}</span> <span class="msg-time">${escapeHtml(time)}</span> <span class="msg-sender" style="color: ${escapeHtml(senderColor)}">${escapeHtml(sender)}</span> <span class="msg-text">${escapeHtml(text)}</span><button class="dismiss-btn danger" onclick="todoRemove(${id})" aria-label="Remove from todos" data-hint="Remove from todos">&times;</button>`;
        item.addEventListener('click', (e) => {
            if (e.target.closest('button')) return;
            // Cross-channel pin: switch channel if needed
            if (msgChannel !== activeChannel) {
                switchChannel(msgChannel);
            }
            scrollToMessage(id);
            togglePinsPanel();
        });
        list.appendChild(item);
    }
}
