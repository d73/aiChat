(() => {
    'use strict';

    const element = name => document.getElementById(`decision-template-${name}`);
    const row = element('check');
    const section = row.closest('details');
    const path = element('path');
    const verify = element('verify');
    const feedback = element('feedback');
    const failure = element('failure');
    const problems = element('problems');
    const states = {
        default: 'Default',
        custom: 'Custom · valid',
        invalid: 'Invalid · using default',
    };
    let checking = false;

    function describeTime(label, value) {
        if (value == null) return '';
        const date = new Date(typeof value === 'number' ? value * 1000 : value);
        return Number.isFinite(date.getTime()) ? `${label} ${date.toLocaleString()}` : '';
    }

    function render(result) {
        if (!Object.hasOwn(states, result.state) || typeof result.path !== 'string' || !result.path) {
            throw new Error('The room returned an unrecognized template status.');
        }
        row.hidden = false;
        row.dataset.state = result.state;
        path.textContent = result.path;
        element('state').textContent = states[result.state];
        element('checked').textContent = describeTime('Checked', result.checked_at);
        problems.hidden = result.state !== 'invalid';

        const diagnostics = Array.isArray(result.diagnostics) ? result.diagnostics : [];
        element('diagnostics').replaceChildren(...diagnostics.slice(0, 5).map(diagnostic => {
            const line = document.createElement('li');
            const position = Number.isSafeInteger(diagnostic.line) ? `Line ${diagnostic.line}: ` : '';
            line.textContent = position + String(diagnostic.message).slice(0, 320);
            return line;
        }));
        switch (result.state) {
        case 'default':
            feedback.textContent = 'No custom file was found. Decision emails use the built-in template.';
            element('help').textContent = 'To customize, save a copy to this path and edit it in Notepad.';
            break;
        case 'custom':
            feedback.textContent = 'Template is valid. Decision emails use your custom file.';
            element('help').textContent = describeTime('File saved', result.saved_at);
            break;
        case 'invalid':
            feedback.textContent = states.invalid;
            element('help').textContent = 'Fix the file in Notepad, then press Verify template.';
            break;
        }
    }

    async function check() {
        if (checking) return;
        checking = true;
        verify.setAttribute('aria-busy', 'true');
        failure.hidden = true;
        feedback.textContent = 'Checking template…';
        try {
            const response = await fetch('/api/settings/decision-email-template/verify', {
                headers: { 'X-Session-Token': window.__SESSION_TOKEN__ || '' },
                cache: 'no-store',
            });
            if (response.status === 403 || response.status === 404) {
                row.hidden = true;
                path.textContent = '';
                return;
            }
            if (!response.ok) throw new Error('The room could not verify the template.');
            render(await response.json());
        } catch {
            feedback.textContent = '';
            failure.textContent = 'The room could not verify the template. Try again.';
            failure.hidden = false;
        } finally {
            verify.removeAttribute('aria-busy');
            checking = false;
        }
    }

    section.addEventListener('toggle', () => {
        if (section.open && row.hidden) check();
    });
    if (section.open) check();
    verify.addEventListener('click', check);
    element('copy').addEventListener('click', async () => {
        try {
            await navigator.clipboard.writeText(path.textContent);
            feedback.textContent = 'Template file path copied.';
        } catch {
            const selection = getSelection();
            const range = document.createRange();
            range.selectNodeContents(path);
            selection.removeAllRanges();
            selection.addRange(range);
            feedback.textContent = 'The template file path is selected for copying.';
        }
    });
})();
