// --- Decision card resolve (with fade animation) ---
function boundJobDecisionRequest(msg, choice) {
    const reopen = msg.metadata.job_reopen;
    const decision = new Map([['Approve', 'approve'], ['Decline', 'decline'], ['Needs clarification', 'clarify']]).get(choice);
    if (!decision) throw new Error('Unknown reopen choice.');
    return {
        path: `/api/jobs/${reopen.job_id}/reopen-requests/${encodeURIComponent(reopen.request_id)}/decision`,
        body: { job_uid: reopen.job_uid, expected_version: reopen.expected_version, decision },
    };
}

async function resolveBoundJobDecision(msg, choice, button) {
    if (button.disabled) return;
    const container = button.closest('.decision-choices');
    const buttons = [...container.querySelectorAll('.decision-choice')];
    buttons.forEach(item => { item.disabled = true; });
    container.querySelector('.decision-feedback')?.remove();
    let stale = false;
    try {
        const { path, body } = boundJobDecisionRequest(msg, choice);
        const response = await fetch(path, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Session-Token': SESSION_TOKEN },
            body: JSON.stringify(body),
        });
        stale = response.status === 409;
        await window.requireOk(response);
        const result = await response.json();
        document.dispatchEvent(new Event('decision-answered'));
        const label = result.choice || choice;
        const recorded = document.createElement('div');
        recorded.className = 'decision-resolved';
        recorded.setAttribute('role', 'status');
        recorded.textContent = `You chose: ${label}`;
        if (result.request?.status === 'pending') {
            recorded.classList.add('decision-feedback');
            container.appendChild(recorded);
            buttons.forEach(item => { item.disabled = false; });
        } else {
            const keepFocus = buttons.includes(document.activeElement);
            container.replaceChildren(recorded);
            if (keepFocus) {
                recorded.tabIndex = -1;
                recorded.focus();
            }
        }
    } catch (error) {
        const feedback = document.createElement('div');
        feedback.className = 'decision-feedback';
        feedback.setAttribute('role', 'status');
        feedback.textContent = stale ? 'This decision is stale. Open the current card.' : error.message;
        container.appendChild(feedback);
        if (!stale) buttons.forEach(item => { item.disabled = false; });
    }
}

async function resolveDecision(msgId, choice) {
    // Fade out buttons immediately
    const msgEl = document.querySelector(`.message[data-id="${msgId}"]`);
    const buttons = msgEl ? msgEl.querySelectorAll('.decision-choice') : [];
    buttons.forEach(btn => { btn.style.opacity = '0.4'; btn.style.pointerEvents = 'none'; });
    try {
        const res = await fetch(`/api/messages/${msgId}/resolve_decision`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Session-Token': SESSION_TOKEN },
            body: JSON.stringify({ choice }),
        });
        if (res.status === 409) {
            const conflict = await res.clone().json().catch(() => null);
            const current = conflict?.message;
            if (current?.id === msgId && decisionJobClosure(current)) {
                updateDecisionCard(document.getElementById(`message-${msgId}`), current);
                return;
            }
        }
        await window.requireOk(res);
        document.dispatchEvent(new Event('decision-answered'));
    } catch (e) {
        if (document.getElementById(`message-${msgId}`)?.querySelector('.decision-job-closed')) return;
        window.showActionError('Could not record your decision. Please try again.', e);
        buttons.forEach(btn => { btn.style.opacity = ''; btn.style.pointerEvents = ''; });
    }
}
window.resolveDecision = resolveDecision;
