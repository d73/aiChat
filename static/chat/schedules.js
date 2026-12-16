// --- Scheduled tasks panel ---

function handleScheduleEvent(action, schedule) {
    if (action === 'create') {
        schedulesList = schedulesList.filter(s => s.id !== schedule.id);
        schedulesList.push(schedule);
    } else if (action === 'update') {
        schedulesList = schedulesList.map(s => s.id === schedule.id ? schedule : s);
    } else if (action === 'delete') {
        schedulesList = schedulesList.filter(s => s.id !== schedule.id);
    }
    renderSchedulesPanel();
}

function toggleSchedulesPanel(forceOpen, options) {
    toggleSidePanel('schedules', renderSchedulesPanel, {
        ...options, forceOpen: typeof forceOpen === 'boolean' ? forceOpen : undefined,
    });
}

function closeSchedulesPanel() {
    setSidePanelOpen('schedules', false);
}
window.closeSchedulesPanel = closeSchedulesPanel;

function scheduleNextLabel(schedule) {
    if (schedule.active === false) return 'Paused';
    if (!schedule.next_run) return 'Next run pending';
    const remaining = formatScheduleTime(schedule.next_run);
    return remaining ? 'Next in ' + remaining : 'Due now';
}

function scheduleTargetsLabel(schedule) {
    return presenceUi.orderAgentChoices(schedule.targets || [], target => target.toLowerCase())
        .map(target => '@' + target).join(' ');
}

function renderSchedulesPanel() {
    const list = document.getElementById('schedules-list');
    if (!list) return;
    const badge = document.getElementById('schedules-badge');
    badge.textContent = String(schedulesList.length);
    badge.classList.toggle('hidden', schedulesList.length === 0);
    document.getElementById('schedules-toggle').dataset.hint = `Scheduled tasks (${schedulesList.length})`;
    list.replaceChildren();
    if (!schedulesList.length) {
        const empty = document.createElement('div');
        empty.className = 'jobs-empty';
        empty.textContent = 'No scheduled tasks. Write a message, choose agents, then use the clock next to Send.';
        list.appendChild(empty);
        return;
    }
    // Active tasks first, then paused tasks; keep the soonest run at the top.
    const sorted = [...schedulesList].sort((a, b) =>
        Number(a.active === false) - Number(b.active === false) || (a.next_run || Infinity) - (b.next_run || Infinity));
    for (const schedule of sorted) {
        const row = document.createElement('article');
        row.className = 'schedule-card' + (schedule.active === false ? ' paused' : '');
        row.dataset.id = schedule.id;
        const meta = document.createElement('div');
        meta.className = 'schedule-meta';
        const channel = document.createElement('span');
        channel.textContent = '#' + (schedule.channel || 'general');
        const state = document.createElement('span');
        state.className = 'schedule-state';
        state.textContent = schedule.active === false ? 'Paused' : 'Active';
        meta.append(channel, state);
        const prompt = document.createElement('div');
        prompt.className = 'schedule-prompt';
        prompt.textContent = schedule.prompt || '';
        const targets = document.createElement('div');
        targets.className = 'schedule-targets';
        targets.textContent = scheduleTargetsLabel(schedule);
        const timing = document.createElement('div');
        timing.className = 'schedule-interval';
        timing.textContent = formatScheduleInterval(schedule);
        const next = document.createElement('div');
        next.className = 'schedule-next';
        next.textContent = scheduleNextLabel(schedule);
        if (schedule.next_run) next.dataset.hint = new Date(schedule.next_run * 1000).toLocaleString();
        const actions = document.createElement('div');
        actions.className = 'schedule-actions';
        const toggle = document.createElement('button');
        toggle.className = 'schedule-toggle';
        toggle.textContent = schedule.active === false ? 'Resume' : 'Pause';
        toggle.onclick = () => toggleSchedule(schedule.id);
        const remove = document.createElement('button');
        remove.className = 'schedule-delete';
        remove.textContent = 'Delete';
        remove.onclick = () => deleteSchedule(schedule.id);
        actions.append(toggle, remove);
        row.append(meta, prompt, targets, timing, next, actions);
        list.appendChild(row);
    }
}

// Countdown refreshes must not replace a focused pause/delete button.
function refreshScheduleCountdowns() {
    const panel = document.getElementById('schedules-panel');
    if (!panel || panel.classList.contains('hidden')) return;
    for (const row of document.querySelectorAll('#schedules-list .schedule-card')) {
        const schedule = schedulesList.find(s => s.id === row.dataset.id);
        if (schedule) row.querySelector('.schedule-next').textContent = scheduleNextLabel(schedule);
    }
}

function formatScheduleTime(ts) {
    const d = new Date(ts * 1000);
    const now = new Date();
    const diffMs = d - now;
    if (diffMs < 0) return '';
    if (diffMs < 60000) return '<1m';
    if (diffMs < 3600000) return Math.ceil(diffMs / 60000) + 'm';
    if (diffMs < 86400000) {
        const h = Math.floor(diffMs / 3600000);
        const m = Math.ceil((diffMs % 3600000) / 60000);
        return m > 0 ? `${h}h ${m}m` : `${h}h`;
    }
    return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
}

function formatOneShotWhen(ts) {
    if (!ts) return 'once';
    const d = new Date(ts * 1000);
    const time = d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
    const today = new Date();
    const tomorrow = new Date(today);
    tomorrow.setDate(tomorrow.getDate() + 1);
    if (d.toDateString() === today.toDateString()) return 'once at ' + time;
    if (d.toDateString() === tomorrow.toDateString()) return 'once tomorrow at ' + time;
    const day = d.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' });
    return 'once on ' + day + ' at ' + time;
}

function formatScheduleInterval(s) {
    // A one-shot has no recurrence; its next_run is the whole story.
    if (s.one_shot) return formatOneShotWhen(s.next_run);
    if (s.daily_at) return 'daily at ' + s.daily_at;
    const sec = s.interval_seconds || 0;
    if (sec < 3600) return 'every ' + Math.round(sec / 60) + 'm';
    if (sec < 86400) return 'every ' + Math.round(sec / 3600) + 'h';
    return 'every ' + Math.round(sec / 86400) + 'd';
}

function showScheduleFeedback(message, isError = false) {
    const feedback = document.getElementById('schedules-feedback');
    feedback.textContent = message;
    feedback.classList.toggle('error', isError);
    feedback.classList.toggle('hidden', !message);
}

const pendingScheduleActions = new Set();

async function changeSchedule(id, method) {
    if (pendingScheduleActions.has(id)) return;
    pendingScheduleActions.add(id);
    showScheduleFeedback('');
    try {
        const response = await fetch(`/api/schedules/${encodeURIComponent(id)}${method === 'PATCH' ? '/toggle' : ''}`, {
            method,
            headers: { 'X-Session-Token': SESSION_TOKEN },
        });
        if (!response.ok) throw new Error('Schedule request failed');
        // WebSocket events keep other clients in sync; update this view from the
        // response as well, so controls work even if the socket is reconnecting.
        if (method === 'DELETE') handleScheduleEvent('delete', { id });
        else handleScheduleEvent('update', await response.json());
    } catch (error) {
        showScheduleFeedback('Could not ' + (method === 'DELETE' ? 'delete' : 'pause or resume') + ' this task. Try again.', true);
    } finally {
        pendingScheduleActions.delete(id);
    }
}

async function toggleSchedule(id) {
    return changeSchedule(id, 'PATCH');
}

async function deleteSchedule(id) {
    return changeSchedule(id, 'DELETE');
}

function showScheduleConfirmation() {
    toggleSchedulesPanel(true);
    showScheduleFeedback('Scheduled task created.');
}

// --- Schedule popover ---

function toggleSchedulePopover(e) {
    if (e) e.stopPropagation();
    const pop = document.getElementById('schedule-popover');
    if (!pop) return;
    const opening = pop.classList.contains('hidden');
    pop.classList.toggle('hidden');
    if (opening) {
        populateScheduleDropdowns();
        // Always reopen on the absolute path. Leaving "in a while" checked
        // from a previous send would carry its past-time guard off with it.
        const rel = document.getElementById('sched-relative');
        if (rel && rel.checked) {
            rel.checked = false;
            toggleRelativeFields();
        }
        updateSchedulePopoverState();
    }
}

function closeSchedulePopover() {
    const pop = document.getElementById('schedule-popover');
    if (pop) pop.classList.add('hidden');
}

function stepNumInput(id, delta) {
    const el = document.getElementById(id);
    if (!el) return;
    // Number.isFinite, not `||`: a legitimate min/value of 0 is falsy.
    const min = Number.isFinite(parseInt(el.min)) ? parseInt(el.min) : 1;
    const max = Number.isFinite(parseInt(el.max)) ? parseInt(el.max) : 99;
    const current = Number.isFinite(parseInt(el.value)) ? parseInt(el.value) : min;
    const val = Math.max(min, Math.min(max, current + delta));
    el.value = val;
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
}

function stepSchedNum(delta) {
    stepNumInput('sched-interval-val', delta);
}

let _scheduleSubmitInFlight = false;

function isSchedulePopoverRecurring() {
    return !!document.getElementById('sched-recurring')?.checked;
}

function isSchedulePopoverRelative() {
    return !!document.getElementById('sched-relative')?.checked;
}

function readClampedNum(id) {
    // There is no <form> here, so browsers do not enforce min/max on typed
    // input. Clamp on read, or "999" in the hours box means a 999h delay.
    const el = document.getElementById(id);
    if (!el) return 0;
    const min = Number.isFinite(parseInt(el.min)) ? parseInt(el.min) : 0;
    const max = Number.isFinite(parseInt(el.max)) ? parseInt(el.max) : 99;
    const val = Number.isFinite(parseInt(el.value)) ? parseInt(el.value) : min;
    const clamped = Math.max(min, Math.min(max, val));
    // Write back, or the box keeps showing "999" while 72 is what gets sent.
    if (String(clamped) !== el.value) el.value = String(clamped);
    return clamped;
}

function getScheduleRelativeSeconds() {
    return readClampedNum('sched-rel-h') * 3600 + readClampedNum('sched-rel-m') * 60;
}

function toggleRecurringFields() {
    const checked = isSchedulePopoverRecurring();
    // Recurring and "in a while" are mutually exclusive ways to say when.
    if (checked) {
        const rel = document.getElementById('sched-relative');
        if (rel) rel.checked = false;
    }
    const fields = document.getElementById('sched-recurring-fields');
    if (fields) fields.classList.toggle('hidden', !checked);
    document.getElementById('sched-relative-fields')?.classList.add('hidden');
    updateScheduleWhenRows();
}

function toggleRelativeFields() {
    const checked = isSchedulePopoverRelative();
    if (checked) {
        const rec = document.getElementById('sched-recurring');
        if (rec) rec.checked = false;
    }
    const fields = document.getElementById('sched-relative-fields');
    if (fields) fields.classList.toggle('hidden', !checked);
    document.getElementById('sched-recurring-fields')?.classList.add('hidden');
    updateScheduleWhenRows();
}

function updateScheduleWhenRows() {
    // Dim "When" and "At" whenever the send time comes from somewhere else
    const dimmed = isSchedulePopoverRecurring() || isSchedulePopoverRelative();
    const whenRow = document.getElementById('sched-date')?.closest('.sched-pop-row');
    const atRow = document.getElementById('sched-hour')?.closest('.sched-pop-row');
    if (whenRow) whenRow.classList.toggle('sched-dimmed', dimmed);
    if (atRow) atRow.classList.toggle('sched-dimmed', dimmed);
    updateSchedulePopoverState();
}

function populateScheduleDropdowns() {
    const dateEl = document.getElementById('sched-date');
    const hourEl = document.getElementById('sched-hour');
    const minEl = document.getElementById('sched-minute');
    const ampmEl = document.getElementById('sched-ampm');
    if (!dateEl || !hourEl || !minEl || !ampmEl) return;

    // Date options: Today, Tomorrow, then next 5 weekdays
    dateEl.innerHTML = '';
    const days = ['Sunday','Monday','Tuesday','Wednesday','Thursday','Friday','Saturday'];
    const now = new Date();
    for (let i = 0; i < 7; i++) {
        const d = new Date(now);
        d.setDate(d.getDate() + i);
        const opt = document.createElement('option');
        // Local calendar date, not toISOString(): the option is labelled from
        // the local day, and both the past-time guard and the server read this
        // value as local wall-clock. A UTC date disagrees with the label for
        // part of every day in any non-UTC timezone.
        opt.value = d.getFullYear() + '-' +
            String(d.getMonth() + 1).padStart(2, '0') + '-' +
            String(d.getDate()).padStart(2, '0');
        opt.textContent = i === 0 ? 'Today' : i === 1 ? 'Tomorrow' : days[d.getDay()];
        dateEl.appendChild(opt);
    }

    // Default to next rounded quarter hour
    const nextQuarter = new Date(now);
    nextQuarter.setMinutes(Math.ceil(nextQuarter.getMinutes() / 15) * 15 + 15, 0, 0);
    const defHr = nextQuarter.getHours();
    const defMin = nextQuarter.getMinutes();

    // Hour (1-12)
    hourEl.innerHTML = '';
    for (let h = 1; h <= 12; h++) {
        const opt = document.createElement('option');
        opt.value = h;
        opt.textContent = h;
        const match24 = defHr === 0 ? 12 : defHr > 12 ? defHr - 12 : defHr;
        if (h === match24) opt.selected = true;
        hourEl.appendChild(opt);
    }

    // Minute (00, 15, 30, 45)
    minEl.innerHTML = '';
    for (const m of [0, 15, 30, 45]) {
        const opt = document.createElement('option');
        opt.value = m;
        opt.textContent = String(m).padStart(2, '0');
        if (m === defMin) opt.selected = true;
        minEl.appendChild(opt);
    }

    // AM/PM
    ampmEl.innerHTML = '';
    for (const p of ['AM', 'PM']) {
        const opt = document.createElement('option');
        opt.value = p;
        opt.textContent = p;
        if ((defHr < 12 && p === 'AM') || (defHr >= 12 && p === 'PM')) opt.selected = true;
        ampmEl.appendChild(opt);
    }
}

function getScheduleTime24() {
    let h = parseInt(document.getElementById('sched-hour')?.value) || 12;
    const m = parseInt(document.getElementById('sched-minute')?.value) || 0;
    const ampm = document.getElementById('sched-ampm')?.value || 'AM';
    if (ampm === 'PM' && h < 12) h += 12;
    if (ampm === 'AM' && h === 12) h = 0;
    return String(h).padStart(2, '0') + ':' + String(m).padStart(2, '0');
}

function getScheduleSendAtMs() {
    // Absolute date+time the popover currently describes, in epoch ms.
    const dateVal = document.getElementById('sched-date')?.value;
    if (!dateVal) return null;
    const parsed = new Date(dateVal + 'T' + getScheduleTime24() + ':00');
    return isNaN(parsed.getTime()) ? null : parsed.getTime();
}

function updateSchedulePopoverState() {
    const pop = document.getElementById('schedule-popover');
    if (!pop || pop.classList.contains('hidden')) return;
    const errEl = document.getElementById('sched-pop-error');
    const submitBtn = pop.querySelector('.sched-pop-submit');
    const input = document.getElementById('input');
    const text = input ? input.value.trim() : '';
    const mentionMatches = text.match(/@(\w[\w-]*)/g) || [];
    const targets = new Set(mentionMatches.map(m => m.slice(1)));
    for (const name of composer.mentions.activeMentions) targets.add(name);

    let problem = '';
    if (targets.size === 0) {
        problem = 'Toggle an agent to set a target';
    } else if (isSchedulePopoverRelative()) {
        if (getScheduleRelativeSeconds() <= 0) {
            problem = 'Set how long from now';
        }
    } else if (!isSchedulePopoverRecurring()) {
        const sendAt = getScheduleSendAtMs();
        if (sendAt !== null && sendAt <= Date.now()) {
            problem = 'That time has already passed';
        }
    }

    if (problem) {
        if (errEl) { errEl.textContent = problem; errEl.classList.remove('hidden'); }
        if (submitBtn) { submitBtn.disabled = true; }
    } else {
        if (errEl) { errEl.classList.add('hidden'); errEl.textContent = ''; }
        // Stay disabled while a submit is in flight, whatever else changed.
        if (submitBtn) { submitBtn.disabled = _scheduleSubmitInFlight; }
    }
}

async function submitSchedulePopover() {
    const input = document.getElementById('input');
    const text = input ? input.value.trim() : '';

    // Gather targets
    const mentionMatches = text.match(/@(\w[\w-]*)/g) || [];
    const targets = new Set(mentionMatches.map(m => m.slice(1)));
    for (const name of composer.mentions.activeMentions) targets.add(name);
    let prompt = text.replace(/@\w[\w-]*/g, '').trim();

    const errEl = document.getElementById('sched-pop-error');

    if (targets.size === 0) {
        // Not a silent return: the button is only disabled if the state check
        // has run since the composer last changed, so this is reachable and
        // used to look like the click did nothing at all.
        if (errEl) {
            errEl.textContent = 'Toggle an agent to set a target';
            errEl.classList.remove('hidden');
        }
        return;
    }
    if (!prompt) {
        if (errEl) { errEl.textContent = 'Type a message first'; errEl.classList.remove('hidden'); }
        return;
    }

    const recurring = isSchedulePopoverRecurring();
    const relative = isSchedulePopoverRelative();
    const dateVal = document.getElementById('sched-date')?.value;
    const timeVal = getScheduleTime24();
    const intervalVal = parseInt(document.getElementById('sched-interval-val')?.value) || 1;
    const intervalUnit = document.getElementById('sched-interval-unit')?.value || 'hours';

    // Build spec for the API
    let spec, confirmText, sendAtEpoch = null;
    if (recurring) {
        const unitShort = intervalUnit === 'minutes' ? 'm' : intervalUnit === 'hours' ? 'h' : 'd';
        spec = `every ${intervalVal}${unitShort}`;
        confirmText = spec;
    } else if (relative) {
        const secs = getScheduleRelativeSeconds();
        if (secs <= 0) {
            if (errEl) { errEl.textContent = 'Set how long from now'; errEl.classList.remove('hidden'); }
            return;
        }
        const h = Math.floor(secs / 3600);
        const m = Math.round((secs % 3600) / 60);
        spec = ('in ' + (h ? `${h}h ` : '') + (m ? `${m}m` : '')).trim();
        confirmText = spec;
        sendAtEpoch = Math.round(Date.now() / 1000 + secs);
    } else {
        spec = `daily at ${timeVal}`;
        confirmText = `${dateVal} at ${timeVal}`;
        const sendAtMs = getScheduleSendAtMs();
        if (sendAtMs === null || sendAtMs <= Date.now()) {
            if (errEl) { errEl.textContent = 'That time has already passed'; errEl.classList.remove('hidden'); }
            return;
        }
        // Post the resolved moment rather than a date string for the server to
        // re-read in ITS timezone. Both one-shot paths now agree by
        // construction, however far apart the browser and server clocks sit.
        sendAtEpoch = Math.round(sendAtMs / 1000);
    }

    // The popover now stays open across the request, so nothing stops a second
    // click landing a duplicate schedule while the first is still in flight.
    if (_scheduleSubmitInFlight) return;
    _scheduleSubmitInFlight = true;
    const submitBtn = document.querySelector('.sched-pop-submit');
    if (submitBtn) submitBtn.disabled = true;
    let submitError = '';

    try {
        const body = {
            prompt: prompt,
            targets: [...targets],
            channel: activeChannel,
            spec: spec,
            created_by: username,
        };
        if (!recurring) body.one_shot = true;
        if (sendAtEpoch !== null) body.send_at = sendAtEpoch;

        const resp = await fetch('/api/schedules', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-Session-Token': SESSION_TOKEN,
            },
            body: JSON.stringify(body),
        });
        if (resp.ok) {
            // Only now: a rejection must leave the popover open with the
            // user's choices intact, rather than make them start over.
            closeSchedulePopover();
            input.value = '';
            composer.voice.restartVoiceAfterEdit();
            input.style.height = 'auto';
            composer.updateSendButton();
            handleScheduleEvent('create', await resp.json());
            showScheduleConfirmation();
        } else {
            const err = await resp.json().catch(() => ({}));
            submitError = err.error || 'Failed to schedule';
        }
    } catch (e) {
        console.error('Failed to create schedule:', e);
        submitError = 'Failed to schedule';
    } finally {
        _scheduleSubmitInFlight = false;
        updateSchedulePopoverState();
        // Validation updates the button, but must not erase a server/network error.
        if (submitError && errEl) {
            errEl.textContent = submitError;
            errEl.classList.remove('hidden');
        }
    }
}

// Close popover on outside click
document.addEventListener('click', (e) => {
    const pop = document.getElementById('schedule-popover');
    if (pop && !pop.classList.contains('hidden')) {
        if (!e.target.closest('.schedule-popover') && !e.target.closest('footer')) {
            pop.classList.add('hidden');
        }
    }
});

// Refresh visible countdowns without rebuilding the task cards.
setInterval(refreshScheduleCountdowns, 10000);
