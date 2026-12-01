export function getAvailableAgents() {
    return Object.entries(window.agentConfig || {})
        .filter(([_, cfg]) => cfg.state === 'active')
        .map(([name]) => name);
}

export function autoCast(roles, agents) {
    const cast = {};
    let pool = [...agents];
    for (const role of roles) {
        if (!pool.length) pool = [...agents];
        if (!pool.length) return null;
        cast[role] = pool.shift();
    }
    return cast;
}

export function syncSessionCastRole(selectEl) {
    const role = selectEl?.dataset?.role;
    if (!role) return;
    const value = selectEl.value;
    document.querySelectorAll('.session-cast-select').forEach(sel => {
        if (sel !== selectEl && sel.dataset.role === role) {
            sel.value = value;
        }
    });
}

export function buildSessionCastEditor(tmpl, cast, assignees) {
    const phases = tmpl.phases || [];
    if (!phases.length) {
        return (tmpl.roles || []).map(role => {
            const assigned = cast ? cast[role] : '';
            const options = assignees.map(a =>
                `<option value="${window.escapeHtml(a)}" ${a === assigned ? 'selected' : ''}>${window.escapeHtml(a)}</option>`
            ).join('');
            return `<div class="session-cast-row">
                <span class="session-cast-role">${window.escapeHtml(role)}</span>
                <select class="session-cast-select" data-role="${window.escapeHtml(role)}" onchange="syncSessionCastRole(this)">${options}</select>
            </div>`;
        }).join('');
    }

    return phases.map((phase, idx) => {
        const participantRows = (phase.participants || []).map(role => {
            const assigned = cast ? cast[role] : '';
            const options = assignees.map(a =>
                `<option value="${window.escapeHtml(a)}" ${a === assigned ? 'selected' : ''}>${window.escapeHtml(a)}</option>`
            ).join('');
            return `<div class="session-cast-row">
                <span class="session-cast-role">${window.escapeHtml(role)}</span>
                <select class="session-cast-select" data-role="${window.escapeHtml(role)}" onchange="syncSessionCastRole(this)">${options}</select>
            </div>`;
        }).join('');

        return `<div class="session-cast-phase">
            <div class="session-cast-phase-head">
                <span class="session-cast-phase-num">${idx + 1}.</span>
                <span class="session-cast-phase-name">${window.escapeHtml(phase.name || `Phase ${idx + 1}`)}</span>
            </div>
            <div class="session-cast-phase-list">${participantRows}</div>
        </div>`;
    }).join('');
}

export function readLaunchInputs() {
    const goal = document.getElementById('session-goal-input')?.value.trim() || '';
    const cast = {};
    document.querySelectorAll('#session-step-cast .session-cast-select').forEach(select => {
        cast[select.dataset.role] = select.value;
    });
    document.getElementById('session-launcher-modal')?.remove();
    return { goal, cast };
}
