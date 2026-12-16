import { autoCast, buildSessionCastEditor, getAvailableAgents, readLaunchInputs } from './cast.js';
import { fetchSessionTemplates } from './launcher.js?v=3';

export function runDraft(msgId) {
    const el = document.querySelector(`.message[data-id="${msgId}"]`);
    if (!el || !el.dataset.draftTemplate) return;
    const tmpl = JSON.parse(el.dataset.draftTemplate);

    // Open the cast preview modal with draft context
    showDraftCastPreview(tmpl, msgId);
}

function showDraftCastPreview(tmpl, draftMsgId) {
    const agents = getAvailableAgents();
    const cast = autoCast(tmpl.roles || [], agents);
    const assignees = [...window.orderAgentChoices(agents, name => name), window.username];

    let existing = document.getElementById('session-launcher-modal');
    if (existing) existing.remove();

    const modal = document.createElement('div');
    modal.id = 'session-launcher-modal';
    modal.className = 'session-launcher-overlay';
    modal.onclick = (e) => { if (e.target === modal) modal.remove(); };

    const roleRows = buildSessionCastEditor(tmpl, cast, assignees);

    modal.innerHTML = `
        <div class="session-launcher-dialog">
            <div class="session-launcher-header">
                <span>${window.escapeHtml(tmpl.name || '?')} -- Cast</span>
                <button onclick="this.closest('.session-launcher-overlay').remove()">&times;</button>
            </div>
            <div class="session-launcher-goal">
                <input id="session-goal-input" type="text" placeholder="Goal (optional)" />
            </div>
            <div id="session-step-cast">
                <div class="session-cast-list">${roleRows}</div>
                <button class="session-start-btn" onclick="launchDraftSession(${draftMsgId})">Start Session</button>
            </div>
        </div>
    `;
    document.body.appendChild(modal);
}

export async function launchDraftSession(draftMsgId) {
    const { goal, cast } = readLaunchInputs();

    try {
        const res = await fetch('/api/sessions/start', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
            body: JSON.stringify({
                draft_message_id: draftMsgId,
                channel: window.activeChannel,
                cast: cast,
                goal: goal,
                started_by: window.username,
            }),
        });
        if (!res.ok) {
            const data = await res.json();
            alert(data.error || 'Failed to start session from draft');
        }
    } catch (e) {
        alert('Error: ' + e.message);
    }
}

export async function saveDraft(msgId, btn) {
    try {
        const res = await fetch('/api/sessions/save-draft', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
            body: JSON.stringify({ message_id: msgId }),
        });
        if (res.ok) {
            if (btn) {
                btn.textContent = 'Saved';
                btn.disabled = true;
                btn.classList.add('saved');
            }
            fetchSessionTemplates();
        } else {
            const data = await res.json();
            alert(data.error || 'Failed to save template');
        }
    } catch (e) {
        alert('Error: ' + e.message);
    }
}

export function requestDraftChanges(draftId, proposedBy, msgId) {
    const el = document.querySelector(`.message[data-id="${msgId}"]`);
    if (!el) return;
    const actions = el.querySelector('.proposal-actions') || el.querySelector('.session-draft-actions');
    if (!actions) return;

    // Only allow one inline editor per draft card.
    const existingInputs = el.querySelectorAll('.draft-changes-input');
    if (existingInputs.length) {
        existingInputs.forEach((row, idx) => {
            if (idx > 0) row.remove();
        });
        existingInputs[0].querySelector('textarea')?.focus();
        return;
    }

    const inputRow = document.createElement('div');
    inputRow.className = 'draft-changes-input';
    inputRow.innerHTML = `
        <textarea class="draft-changes-textarea" rows="2" placeholder="What changes do you want?"></textarea>
        <div class="draft-changes-btns">
            <button class="session-draft-btn run" onclick="submitDraftChanges('${window.escapeHtml(draftId)}', '${window.escapeHtml(proposedBy)}', ${msgId})">Send</button>
            <button class="session-draft-btn dismiss" onclick="dismissDraftChanges(this)">Cancel</button>
        </div>
    `;
    actions.after(inputRow);
    const ta = inputRow.querySelector('textarea');
    ta.focus();
    ta.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && !e.shiftKey) {
            e.preventDefault();
            submitDraftChanges(draftId, proposedBy, msgId);
        }
        if (e.key === 'Escape') inputRow.remove();
    });
}

export function submitDraftChanges(draftId, proposedBy, msgId) {
    const el = document.querySelector(`.message[data-id="${msgId}"]`);
    if (!el) return;
    const inputRow = el.querySelector('.draft-changes-input');
    const ta = inputRow?.querySelector('textarea');
    const feedback = ta?.value?.trim();
    if (!feedback) return;

    const tmplJson = el.dataset.draftTemplate || '';
    const text = `@${proposedBy} Please revise session draft [${draftId}]: ${feedback}\n\nCurrent draft:\n\`\`\`session\n${tmplJson}\n\`\`\``;
    if (window.ws && window.ws.readyState === WebSocket.OPEN) {
        window.ws.send(JSON.stringify({
            type: 'message',
            text: text,
            sender: window.username,
            channel: window.activeChannel,
        }));
    } else {
        alert('Connection lost. Reconnect and try again.');
        return;
    }
    if (inputRow) inputRow.remove();
}

export function dismissDraft(msgId) {
    fetch(`/api/messages/${msgId}/demote`, {
        method: 'POST',
        headers: { 'X-Session-Token': window.SESSION_TOKEN },
    }).then((res) => {
        if (!res.ok) alert('Failed to dismiss session proposal (HTTP ' + res.status + ')');
    }).catch((e) => {
        console.error('Failed to demote session draft:', e);
        alert('Failed to dismiss session proposal');
    });
}

export function dismissDraftChanges(btn) {
    const row = btn.closest('.draft-changes-input');
    if (row) row.remove();
}
