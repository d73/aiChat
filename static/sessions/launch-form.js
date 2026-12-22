import { readLaunchInputs } from './cast.js?v=2';

export function createSessionModal() {
    document.getElementById('session-launcher-modal')?.remove();

    const modal = document.createElement('div');
    modal.id = 'session-launcher-modal';
    modal.className = 'session-launcher-overlay';
    modal.onclick = (e) => { if (e.target === modal) modal.remove(); };
    return modal;
}

export async function startSession(source) {
    const draft = 'draft_message_id' in source;
    const { goal, cast } = readLaunchInputs();

    try {
        const res = await fetch('/api/sessions/start', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
            body: JSON.stringify({
                ...source,
                channel: window.activeChannel,
                cast,
                goal,
                started_by: window.username,
            }),
        });
        if (!res.ok) {
            const data = await res.json();
            alert(data.error || (draft ? 'Failed to start session from draft' : 'Failed to start session'));
        }
    } catch (e) {
        alert((draft ? 'Error: ' : 'Error starting session: ') + e.message);
    }
}
