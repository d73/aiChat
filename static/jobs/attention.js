/**
 * Personal Job requests derived from the public board and live thread events.
 * The state is session-local and follows the existing Job unread behavior.
 */
window.createJobAttention = function ({ getJobs, isViewing, onChange, lookupDecision }) {
    const requests = new Map();
    const acknowledged = new Map();
    const mentions = new Map();
    const seenMessageIds = new Map();
    const decisions = new Map();

    function reasons(jobId) {
        if (document.documentElement.dataset.channelAttention === 'off'
            || !document.documentElement.dataset.channelAttention || isViewing(jobId)) return [];
        const seen = acknowledged.get(jobId);
        return [...new Set([...(requests.get(jobId) || [])]
            .filter(([key]) => !seen?.has(key)).map(([, label]) => label))];
    }

    function decisionKey(channel, id, uid) {
        return JSON.stringify([channel || 'general', id, uid]);
    }

    function isOperatorDecision(message) {
        const meta = message?.metadata;
        return message?.type === 'decision' && !message.deleted && meta?.choices?.length > 0
            && !meta.resolved && Object.keys(meta).every(key => ['choices', 'resolved', 'chosen'].includes(key));
    }

    function loadDecision(key, entry, notify) {
        const lookup = lookupDecision(entry.id);
        entry.lookup = lookup;
        lookup.then(message => {
            if (decisions.get(key) !== entry || entry.lookup !== lookup) return;
            delete entry.lookup;
            entry.pending = isOperatorDecision(message)
                && decisionKey(message.channel, message.id, message.uid) === key;
            onChange(sync(notify));
        }).catch(() => {
            if (decisions.get(key) !== entry || entry.lookup !== lookup) return;
            delete entry.lookup;
            if (!Object.hasOwn(entry, 'pending')) decisions.delete(key);
        });
    }

    function sync(notify = false, { refreshDecisions = false } = {}) {
        const jobs = getJobs();
        const ids = new Set(jobs.map(job => job.id));
        const referenced = new Set();
        const added = [];
        const me = String(window.username || '').toLowerCase();

        for (const job of jobs) {
            const next = new Map();
            if (job.status !== 'archived' && job.lifecycle?.core_id !== 'core.closed') {
                if (me && String(job.waiting_on || '').toLowerCase() === me) {
                    next.set('wait', 'Waiting on ' + window.username);
                }
                for (const id of mentions.get(job.id) || []) {
                    next.set('mention:' + id, 'Unread @' + window.username + ' mention');
                }
                for (const link of job.decision_cards || []) {
                    const key = decisionKey(job.channel, link.message_id, link.message_uid);
                    referenced.add(key);
                    let entry = decisions.get(key);
                    if (!entry) {
                        entry = { id: link.message_id };
                        decisions.set(key, entry);
                        loadDecision(key, entry, notify);
                    } else if (refreshDecisions) {
                        // A snapshot follows reconnect, but its history may omit the linked card.
                        loadDecision(key, entry, false);
                    }
                    if (entry.pending) next.set(key, 'Decision awaiting your choice');
                }
            }

            const previous = requests.get(job.id);
            requests.set(job.id, next);
            const seen = acknowledged.get(job.id);
            if (seen) for (const key of seen) if (!next.has(key)) seen.delete(key);
            if (isViewing(job.id)) acknowledged.set(job.id, new Set(next.keys()));
            // Waiting assignments update labels and counts without opening or scrolling Jobs.
            else if (notify && [...next.keys()].some(key => key !== 'wait' && !previous?.has(key)) && reasons(job.id).length) {
                added.push(job.id);
            }
        }

        for (const map of [requests, acknowledged, mentions, seenMessageIds]) {
            for (const id of map.keys()) if (!ids.has(id)) map.delete(id);
        }
        for (const key of decisions.keys()) if (!referenced.has(key)) decisions.delete(key);
        return added;
    }

    function threadIds(jobId) {
        if (!seenMessageIds.has(jobId)) seenMessageIds.set(jobId, new Set());
        return seenMessageIds.get(jobId);
    }

    function seedThread(job) {
        const seen = threadIds(job.id);
        for (const { id } of job.messages || []) {
            if (Number.isInteger(id)) seen.add(id);
        }
    }

    function noteMessage(jobId, message, own) {
        const id = message.id;
        if (!Number.isInteger(id)) return true;
        const seen = threadIds(jobId);
        if (seen.has(id)) return false;
        seen.add(id);
        if (!own && !isViewing(jobId) && !message.deleted && message.sender
            && message.sender !== 'system' && ['chat', 'decision'].includes(message.type || 'chat')
            && window.mentionsUser?.(message.text)) {
            if (!mentions.has(jobId)) mentions.set(jobId, new Set());
            mentions.get(jobId).add(id);
        }
        return true;
    }

    function markRead(jobId) {
        mentions.delete(jobId);
        acknowledged.set(jobId, new Set(requests.get(jobId)?.keys()));
    }

    function noteDecision(message) {
        const key = decisionKey(message?.channel, message?.id, message?.uid);
        const entry = decisions.get(key);
        if (!entry) return;
        delete entry.lookup;
        entry.pending = isOperatorDecision(message);
        onChange(sync(true));
    }

    function removeDecisions(ids) {
        for (const entry of decisions.values()) {
            if (ids.includes(entry.id)) {
                delete entry.lookup;
                entry.pending = false;
            }
        }
        onChange(sync());
    }

    return {
        reasons,
        attentionJobs: () => getJobs().filter(job => reasons(job.id).length).map(job => job.id),
        sync,
        seedThread, noteMessage, markRead, noteDecision, removeDecisions,
        removeMention: (jobId, id) => mentions.get(jobId)?.delete(Number(id)),
    };
};
