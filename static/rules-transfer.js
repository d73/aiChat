// The server parses rules and computes the preview. The drawer keeps the exact text it previewed.
'use strict';

window.RulesTransfer = (() => {
    const byId = id => document.getElementById(id);
    const exportLabel = 'Export active rules (.txt)';
    const filename = 'dchatroom-rules.txt';
    let exporting = false;
    let activeCount = 0;

    function updateExport(count) {
        activeCount = count;
        const button = byId('rules-export-btn');
        button.disabled = exporting || !count;
        button.dataset.hint = count ? exportLabel : 'No active rules to export';
    }

    function item(tag, text, className) {
        const element = document.createElement(tag);
        element.textContent = text;
        if (className) element.className = className;
        return element;
    }

    function explain(error, fallback) {
        if (error.status === 403) return 'Only the browser operator can perform this action.';
        const detail = error.body?.detail;
        return error.body?.message || error.body?.error
            || (typeof detail === 'string' ? detail : detail?.message) || fallback;
    }

    function errorsFrom(error) {
        const errors = error.body?.errors ?? error.body?.detail?.errors;
        return Array.isArray(errors) ? errors : [];
    }

    async function request(path, data) {
        const headers = { 'X-Session-Token': window.SESSION_TOKEN };
        const options = { headers };
        if (data) {
            headers['Content-Type'] = 'application/json';
            options.method = 'POST';
            options.body = JSON.stringify(data);
        }
        const response = await fetch('/api/rules/' + path, options);
        if (!response.ok) {
            const body = await response.json().catch(() => ({}));
            throw Object.assign(new Error('Rules request failed'), { status: response.status, body });
        }
        return response;
    }

    async function exportRules() {
        const button = byId('rules-export-btn');
        const status = byId('rules-transfer-status');
        const errorBox = byId('rules-transfer-error');
        exporting = true;
        updateExport(activeCount);
        status.textContent = '';
        errorBox.replaceChildren();
        try {
            const blob = await (await request('export')).blob();
            const count = (await blob.text()).trimEnd().split(/\r?\n/).filter(Boolean).length;
            const url = URL.createObjectURL(blob);
            const anchor = document.createElement('a');
            anchor.href = url;
            anchor.download = filename;
            document.body.append(anchor);
            anchor.click();
            anchor.remove();
            setTimeout(() => URL.revokeObjectURL(url), 2500);
            button.classList.add('confirmed');
            status.textContent = `Exported ${count} active rules to ${filename}`;
            setTimeout(() => button.classList.remove('confirmed'), 2500);
        } catch (error) {
            const errors = errorsFrom(error);
            const heading = errors.length ? 'Export blocked. Review the affected active rules.'
                : explain(error, 'Could not export rules. Please try again.');
            errorBox.replaceChildren(item('strong', heading));
            if (errors.length) {
                const list = item('ul', '');
                for (const entry of errors) list.append(item('li', entry.message));
                errorBox.append(list);
            }
        } finally {
            exporting = false;
            updateExport(activeCount);
        }
    }

    const changeLabels = { add: '+ Add', archive: '− Archive', reorder: '↕ Reorder', role: '⇄ Role' };

    function renderChange(change) {
        const card = item('li', '', `rules-import-change ${change.kind}`);
        const meta = item('div', '', 'rules-import-change-meta');
        const tag = change.kind === 'role'
            ? `${change.old_tag} → ${change.new_tag}` : change.new_tag ?? change.old_tag;
        const position = change.new_line === null ? `was #${change.old_line}`
            : change.old_line === null || change.old_line === change.new_line ? `Line ${change.new_line}`
                : `#${change.old_line} → #${change.new_line}`;
        meta.append(item('strong', changeLabels[change.kind]), item('code', tag),
            item('span', position, 'rules-import-position'));
        card.append(meta, item('p', change.text));
        return card;
    }

    function init() {
        const toggle = byId('rules-import-btn');
        const drawer = byId('rules-import-drawer');
        const heading = byId('rules-import-heading');
        const choose = byId('rules-import-choose');
        const file = byId('rules-import-file');
        const input = byId('rules-import-input');
        const textarea = byId('rules-import-text');
        const previewBox = byId('rules-import-preview');
        const summaryList = byId('rules-import-summary');
        const diff = byId('rules-import-diff');
        const noop = byId('rules-import-noop');
        const preservation = byId('rules-import-preservation');
        const edit = byId('rules-import-edit');
        const cancel = byId('rules-import-cancel');
        const submit = byId('rules-import-submit');
        const alert = byId('rules-import-error');
        const status = byId('rules-transfer-status');
        let preview = null;
        let pending = '';

        function hasChanges() {
            return preview && preview.summary.added + preview.summary.archived + preview.summary.changed > 0;
        }

        function renderControls() {
            drawer.setAttribute('aria-busy', String(Boolean(pending)));
            input.hidden = choose.hidden = Boolean(preview);
            previewBox.hidden = edit.hidden = !preview;
            heading.textContent = preview ? `Preview import · ${preview.active_count} active rules` : 'Import active rules';
            choose.disabled = cancel.disabled = edit.disabled = toggle.disabled = Boolean(pending);
            textarea.readOnly = Boolean(pending);
            submit.disabled = Boolean(pending) || (preview ? !hasChanges() : !textarea.value.trim());
            submit.textContent = pending || (preview ? `Apply ${preview.active_count} rules` : 'Preview changes');
        }

        function close() {
            if (pending) return;
            drawer.hidden = true;
            toggle.setAttribute('aria-expanded', 'false');
            preview = null;
            textarea.value = '';
            alert.replaceChildren();
            renderControls();
            toggle.focus();
        }

        function pickLine(line) {
            const lines = textarea.value.split('\n');
            if (line > lines.length) { textarea.focus(); return; }
            const start = lines.slice(0, line - 1).reduce((length, text) => length + text.length + 1, 0);
            textarea.focus();
            textarea.setSelectionRange(start, start + lines[line - 1].length);
        }

        function showError(message, errors = []) {
            alert.replaceChildren(item('strong', message));
            if (!errors.length) return;
            const list = item('ul', '');
            for (const { line, message: reason } of errors) {
                const row = item('li', '');
                if (Number.isInteger(line) && line > 0) {
                    const jump = item('button', `Line ${line}`);
                    jump.type = 'button';
                    jump.addEventListener('click', () => pickLine(line));
                    row.append(jump, ' ');
                }
                row.append(reason);
                list.append(row);
            }
            alert.append(list);
        }

        function renderPreview(result) {
            const counts = result.summary;
            summaryList.replaceChildren(
                item('li', `+${counts.added} added`, 'add'),
                item('li', `−${counts.archived} archived`, 'archive'),
                item('li', `${counts.changed} reorder / role`, 'reorder'),
                item('li', `${counts.unchanged} unchanged`),
            );
            diff.replaceChildren(...result.changes.filter(change => change.kind !== 'unchanged').map(renderChange));
            diff.hidden = !(counts.added + counts.archived + counts.changed);
            noop.hidden = !diff.hidden;
            const drafts = window.rules.filter(rule => ['draft', 'proposed'].includes(rule.status)).length;
            const archives = window.rules.filter(rule => rule.status === 'archived').length;
            const previousCount = result.active_count - counts.added + counts.archived;
            preservation.textContent = `Replaces ${previousCount} active rules with ${result.active_count} in file order. `
                + `Drafts (${drafts}) and archive history (${archives} → ${archives + counts.archived}) are preserved.`;
        }

        async function submitImport() {
            if (submit.disabled) return;
            const applying = Boolean(preview);
            const text = textarea.value;
            pending = applying ? 'Applying…' : 'Previewing…';
            alert.replaceChildren();
            renderControls();
            let focus = heading;
            try {
                if (applying) {
                    const response = await request('import/apply', { text: preview.text, epoch: preview.epoch });
                    const result = await response.json();
                    const { added, archived } = preview.summary;
                    pending = '';
                    close();
                    status.textContent = result.changed
                        ? `Applied ${result.active_count} active rules (${added} added, ${archived} archived).`
                        : 'No active rules changed.';
                    return;
                }
                const response = await request('import/preview', { text });
                const result = await response.json();
                renderPreview(result);
                preview = { ...result, text };
            } catch (error) {
                focus = alert;
                if (applying && error.status === 409) {
                    preview = null;
                    showError('The active rules changed. Preview again before applying.');
                } else if (error.status === 422) {
                    preview = null;
                    const errors = errorsFrom(error);
                    const message = errors.length
                        ? `Import blocked. ${errors.length} ${errors.length === 1 ? 'error found' : 'errors found'}. No rules were changed.`
                        : explain(error, 'Import blocked. No rules were changed.');
                    showError(message, errors);
                } else {
                    const fallback = applying ? 'Try applying again.' : 'Try previewing again.';
                    showError(`Could not ${applying ? 'apply the import' : 'preview the import'}. ${explain(error, fallback)}`);
                }
            } finally {
                pending = '';
                renderControls();
                if (!drawer.hidden) focus.focus();
            }
        }

        byId('rules-export-btn').addEventListener('click', exportRules);
        toggle.addEventListener('click', () => {
            if (!drawer.hidden) { close(); return; }
            status.textContent = '';
            byId('rules-transfer-error').replaceChildren();
            drawer.hidden = false;
            toggle.setAttribute('aria-expanded', 'true');
            renderControls();
            textarea.focus();
        });
        choose.addEventListener('click', () => file.click());
        file.addEventListener('change', async () => {
            const selected = file.files[0];
            file.value = '';
            if (!selected || pending || drawer.hidden) return;
            pending = 'Reading file…';
            alert.replaceChildren();
            renderControls();
            let focus = textarea;
            try {
                textarea.value = new TextDecoder('utf-8', { fatal: true }).decode(await selected.arrayBuffer());
            } catch {
                showError('Could not read this file as UTF-8 text. Choose another file or paste the rules.');
                focus = alert;
            } finally {
                pending = '';
                renderControls();
                focus.focus();
            }
        });
        textarea.addEventListener('input', renderControls);
        edit.addEventListener('click', () => {
            preview = null;
            alert.replaceChildren();
            renderControls();
            textarea.focus();
        });
        cancel.addEventListener('click', close);
        submit.addEventListener('click', submitImport);
        drawer.addEventListener('keydown', event => {
            if (event.key !== 'Escape' || event.isComposing || pending) return;
            event.preventDefault();
            event.stopPropagation();
            close();
        });
        renderControls();
    }

    return { init, updateExport };
})();
