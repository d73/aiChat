/** Job watchdog actions, alert links and quota status for one board. */
window.createJobWatchdog = function ({ findJob, activeId, postJobAction, openJobFromBreadcrumb, refreshBoard }) {
    const pendingWatchdogActions = new Set();
    const dismissedWatchdogAlerts = new Set();
    let managedAgentStatus = {};
    function onAgentStatus(event) {
        managedAgentStatus = event.data || {};
        const active = findJob(activeId());
        if (active) updateQuotaJobCard(active, false);
    }

    function updateQuotaJobCard(job, reset) {
        const card = document.getElementById('job-quota-card');
        if (!card) return;
        const pause = job.quota_pause_card;
        const fallback = job.quota_fallback;
        const runtime = managedAgentStatus[job.assignee]?.managed_status;
        const held = ['Rate-Limited', 'Sign-in required', 'Check prior work'].includes(runtime);
        card.hidden = !pause && !fallback && !held;
        if (card.hidden) return;
        const title = card.querySelector('#job-quota-title');
        const detail = card.querySelector('#job-quota-detail');
        const deadline = card.querySelector('#job-quota-deadline');
        const actions = card.querySelector('#job-quota-actions');
        const fallbackNote = card.querySelector('#job-quota-fallback');
        const feedback = card.querySelector('#job-quota-feedback');
        if (reset || card.dataset.episode !== (pause?.episode || '')) feedback.textContent = '';
        card.dataset.episode = pause?.episode || '';
        title.textContent = pause?.state === 'transferred' ? `Quota handoff completed on Job #${job.id}`
            : pause ? `${job.assignee} is quota-paused on Job #${job.id}` : 'Assigner is quota-paused';
        const minutes = Math.max(0, Math.ceil((pause?.deadline - Date.now() / 1000) / 60));
        deadline.textContent = pause?.state === 'waiting' && pause.deadline
            ? (minutes ? `Auto-handoff in ${minutes}m` : 'Auto-handoff due') : '';
        const reason = { quota: 'Usage limit reached', spend_limit: 'Monthly spend limit reached',
            both: 'Usage and monthly spend limits reached' }[pause?.reason];
        const retry = pause?.retry_at ? new Date(pause.retry_at).toLocaleTimeString([], {
            hour: 'numeric', minute: '2-digit',
        }) : '';
        detail.textContent = pause?.state === 'transferred' ? 'Ownership and checkpoint transferred.'
            : [reason, retry && `provider retry ~${retry}`, pause?.detail, pause?.state === 'offered' && 'Handoff offered',
                pause && 'Ownership and checkpoint are preserved'].filter(Boolean).join(' · ');
        actions.hidden = !pause || pause.state === 'transferred' || !window.quotaHandoffEditable;
        fallbackNote.hidden = !fallback;
        fallbackNote.textContent = fallback?.name
            ? `Temporary assigner fallback active (${fallback.name}) for Waiting on, reassignment and closure.`
            : fallback ? 'No eligible assigner fallback is available.' : '';
        if (!pause && held) {
            title.textContent = job.assignee + ' · ' + runtime + ' · Job #' + job.id;
            detail.textContent = 'Automatic work paused. Ownership is preserved. '
                + (runtime === 'Sign-in required' ? 'Sign in locally, then check' : 'Check')
                + ' the managed pane before resuming or ask the assigner to reassign.';
        }
        for (const button of actions.querySelectorAll('button')) {
            button.onclick = async () => {
                const episode = pause.episode;
                const isCurrent = () => activeId() === job.id && card.dataset.episode === episode;
                button.disabled = true;
                try {
                    const updated = await postJobAction(`/api/jobs/${job.id}/quota-handoff`, {
                        episode, choice: button.dataset.quotaChoice,
                    });
                    if (isCurrent()) {
                        updateQuotaJobCard(updated, false);
                        feedback.textContent = button.dataset.quotaChoice === 'wait' ? 'Keeping current handoff policy.'
                            : updated.quota_pause_card?.detail || 'Handoff offered.';
                    }
                } catch (error) {
                    if (isCurrent()) {
                        feedback.textContent = error.message || 'Could not update quota handoff.';
                    }
                } finally {
                    button.disabled = false;
                }
            };
        }
    }

    function updateJobWatchdogHeader(job, reset = false) {
        updateQuotaJobCard(job, reset);
        const badge = document.getElementById('job-stalled-indicator');
        const button = document.getElementById('job-watchdog-snooze');
        const controls = document.getElementById('job-watchdog-controls');
        badge.hidden = job.watchdog?.stalled !== true;
        button.hidden = !window.SESSION_TOKEN || !job.watchdog || job.status !== 'done';
        const until = job.watchdog?.snoozed_until;
        button.dataset.hint = until > Date.now() / 1000
            ? 'Snooze watchdog (snoozed until ' + new Date(until * 1000).toLocaleString() + ')'
            : 'Snooze watchdog';
        button.setAttribute('aria-label', button.dataset.hint);
        controls.hidden = button.hidden;
        if (reset || button.hidden) {
            controls.querySelector('[role="status"]').textContent = '';
            setWatchdogDurations(button, controls.querySelector('.job-watchdog-durations'), false);
        }
    }

    function setWatchdogDurations(toggle, durations, open) {
        durations.hidden = !open;
        toggle.setAttribute('aria-expanded', String(open));
    }

    function bindWatchdogSnooze(toggle, controls, getTarget) {
        const durations = controls.querySelector('.job-watchdog-durations');
        toggle.addEventListener('click', () => {
            setWatchdogDurations(toggle, durations, durations.hidden);
            if (!durations.hidden) durations.querySelector('button').focus();
        });
        durations.addEventListener('keydown', event => {
            if (event.key !== 'Escape') return;
            event.stopPropagation();
            setWatchdogDurations(toggle, durations, false);
            toggle.focus();
        });
        for (const button of durations.querySelectorAll('button')) {
            button.addEventListener('click', async () => {
                const target = getTarget();
                const action = { action: 'snooze', minutes: Number(button.dataset.minutes) };
                const saved = await runWatchdogAction(target, action, controls);
                if (getTarget()?.uid !== target?.uid) return;
                if (!controls.isConnected || controls.hidden) return;
                if (saved) {
                    setWatchdogDurations(toggle, durations, false);
                    toggle.focus();
                } else {
                    button.focus();
                }
            });
        }
    }

    async function runWatchdogAction(target, body, controls) {
        const feedback = controls.querySelector('[role="status"]');
        const current = findJob(target?.id);
        if (!current || current.uid !== target.uid || current.status !== 'done' || !current.watchdog) {
            feedback.textContent = 'The watchdog is unavailable for this Job.';
            return false;
        }
        if (pendingWatchdogActions.has(current.uid)) {
            feedback.textContent = 'A watchdog action is already pending for this Job.';
            return false;
        }
        const priorWatchdog = current.watchdog;
        const buttons = controls.querySelectorAll('button');
        const report = message => {
            if (controls.id !== 'job-watchdog-controls' || activeId() === current.id) feedback.textContent = message;
        };
        pendingWatchdogActions.add(current.uid);
        buttons.forEach(button => { button.disabled = true; });
        feedback.textContent = body.action === 'snooze' ? 'Snoozing watchdog…' : 'Re-pinging agent…';
        try {
            const updated = await postJobAction(`/api/jobs/${current.id}/watchdog/actions`, body);
            const latest = findJob(current.id);
            // A newer snapshot or event always takes precedence over the action response.
            if (latest?.uid === current.uid && latest.watchdog === priorWatchdog && updated.uid === current.uid) {
                latest.watchdog = updated.watchdog;
                if (activeId() === latest.id) updateJobWatchdogHeader(latest);
                refreshBoard();
            }
            report(body.action === 'snooze' ? 'Watchdog snoozed.' : 'Agent re-ping sent.');
            return true;
        } catch (error) {
            report(error.message);
            return false;
        } finally {
            pendingWatchdogActions.delete(current.uid);
            buttons.forEach(button => { button.disabled = false; });
        }
    }

    function appendJobWatchdogAlert(el, msg) {
        const alert = msg.metadata?.job_watchdog;
        if (!['leader', 'operator'].includes(alert?.stage) || !Number.isSafeInteger(alert.job_id) || alert.job_id < 1
            || typeof alert.job_uid !== 'string' || !alert.job_uid || alert.job_url !== `/?job=${alert.job_id}`
            || dismissedWatchdogAlerts.has(msg.id)) return;
        const target = { id: alert.job_id, uid: alert.job_uid };
        const controls = document.createElement('div');
        controls.className = 'job-watchdog-alert';
        controls.innerHTML = `
            <a class="job-watchdog-link" href="${alert.job_url}">Open Job #${target.id}</a>
            ${alert.stage === 'operator' && window.SESSION_TOKEN ? `<div class="job-watchdog-buttons" role="group" aria-label="Watchdog actions">
                <button class="decision-choice" type="button">Re-ping agent</button>
                <button class="decision-choice" type="button" aria-expanded="false">Snooze watchdog</button>
                <button class="decision-choice" type="button">Leave as-is</button>
            </div>` : ''}
            <div class="job-watchdog-feedback" role="status"></div>`;
        const link = controls.querySelector('a');
        link.addEventListener('click', event => {
            const job = findJob(target.id);
            if (job && job.uid !== target.uid) {
                event.preventDefault();
                controls.querySelector('[role="status"]').textContent = 'This alert no longer matches the linked Job.';
            } else if (job && !(event.ctrlKey || event.metaKey || event.shiftKey || event.altKey)) {
                event.preventDefault();
                void openJobFromBreadcrumb(job.id);
            }
        });
        const [reping, snooze, leave] = controls.querySelectorAll('.job-watchdog-buttons button');
        if (reping) {
            const durations = document.getElementById('job-watchdog-durations').cloneNode(true);
            durations.id = `watchdog-alert-durations-${msg.id}`;
            durations.hidden = true;
            durations.querySelectorAll('button').forEach(button => { button.disabled = false; });
            snooze.setAttribute('aria-controls', durations.id);
            controls.querySelector('[role="status"]').before(durations);
            bindWatchdogSnooze(snooze, controls, () => target);
            reping.addEventListener('click', async () => {
                await runWatchdogAction(target, { action: 'reping' }, controls);
                if (controls.isConnected) reping.focus();
            });
            leave.addEventListener('click', () => {
                dismissedWatchdogAlerts.add(msg.id);
                const destination = el.querySelector('.chat-bubble') || el;
                destination.tabIndex = -1;
                destination.focus({ preventScroll: true });
                controls.remove();
            });
        }
        if (el.classList.contains('system-msg')) el.classList.add('job-watchdog-system-message');
        const text = el.querySelector('.msg-text');
        if (text) text.after(controls);
        else el.append(controls);
    }

    function bindHeader() {
        bindWatchdogSnooze(document.getElementById('job-watchdog-snooze'),
            document.getElementById('job-watchdog-controls'),
            () => findJob(activeId()));
    }

    return { updateJobWatchdogHeader, appendJobWatchdogAlert, bindHeader, onAgentStatus };
};
