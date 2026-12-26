const kinds = { reminder: 'Reminder', assignment: 'Assignment wake', quota: 'Quota handoff', review: 'Review reminder' };
const states = { pending: 'Queued', sent: 'Delivered', uncertain: 'Uncertain', cancelled: 'Cancelled' };
const when = seconds => new Date(seconds * 1000).toLocaleString();

export function showEvents(open, read) {
    const filters = new URLSearchParams();
    const path = '/api/jobs/events';

    async function detail(id) {
        const { pane, current } = open('Delivery details · Read only', 'Loading…', list, 'Events');
        try {
            const event = await read(path + '/' + encodeURIComponent(id));
            if (!current()) return;
            pane.innerHTML = `<small></small><h2></h2><strong></strong><h3>Recorded events</h3>
                <ol></ol><aside hidden><h3>Needs review</h3>Delivery may have succeeded.
                Automatic retry is paused to avoid a duplicate. Check with the recipient before sending again.</aside>`;
            pane.querySelector('small').textContent = `${kinds[event.kind]} · #${event.job_id} · #${event.channel}`;
            pane.querySelector('h2').textContent = event.title;
            pane.querySelector('strong').textContent = `Delivery #${event.id} · ${states[event.state]}`;
            for (const item of event.history) {
                const line = document.createElement('li');
                line.textContent = when(item.time) + ' · ' + item.label;
                pane.querySelector('ol').append(line);
            }
            pane.querySelector('aside').hidden = event.state !== 'uncertain';
        } catch {
            if (current()) pane.textContent = 'Delivery details unavailable.';
        }
    }

    function list() {
        const { pane, current } = open('Events', `<h3>Delivery monitor</h3>
            <footer><select aria-label="Event type"><option value="">All events</option></select>
            <select aria-label="Delivery state"><option value="">All states</option></select>
            <button>Refresh</button></footer><small>Only events you can access · Newest first</small>
            <p role="status"></p><div></div><button hidden>Load older events</button>`);
        const [refresh, older] = pane.querySelectorAll('button');
        const rows = pane.querySelector('div');
        const status = pane.querySelector('[role=status]');
        let sequence = 0;
        let uncertain = 0;
        async function load(cursor) {
            const request = ++sequence;
            const params = new URLSearchParams(filters);
            if (cursor) params.set('cursor', cursor);
            else {
                rows.replaceChildren();
                uncertain = 0;
            }
            older.hidden = true;
            status.textContent = 'Loading…';
            try {
                const result = await read(path + '?' + params);
                if (!current() || request !== sequence) return;
                for (const event of result.events) {
                    const row = document.createElement('button');
                    row.className = 'delivery-row';
                    row.innerHTML = '<span></span><b></b><small></small>';
                    row.querySelector('span').textContent = '#' + event.job_id + ' · ' + kinds[event.kind];
                    row.querySelector('b').textContent = states[event.state];
                    row.dataset.state = event.state;
                    row.querySelector('small').textContent = when(event.time) + ' · #' + event.channel;
                    row.onclick = () => detail(event.id);
                    rows.append(row);
                    if (event.state === 'uncertain') uncertain++;
                }
                status.textContent = rows.childElementCount ? `${uncertain} needing review shown` : 'No matching events';
                older.hidden = !result.next_cursor;
                older.onclick = () => load(result.next_cursor);
            } catch {
                if (!current() || request !== sequence) return;
                rows.replaceChildren();
                status.textContent = 'Events unavailable. Refresh to retry.';
            }
        }
        pane.querySelectorAll('select').forEach((select, index) => {
            const key = index ? 'state' : 'kind';
            for (const [value, label] of Object.entries(index ? states : kinds)) select.add(new Option(label, value));
            select.value = filters.get(key) || '';
            select.onchange = () => {
                if (select.value) filters.set(key, select.value);
                else filters.delete(key);
                load();
            };
        });
        refresh.onclick = () => load();
        load();
    }
    list();
}
