(() => {
    'use strict';

    const form = document.getElementById('visible-controls');
    const options = [...form.querySelectorAll('input[type="checkbox"]')];
    const controls = new Map(options.map(input => [
        input.value,
        input.value === 'add-channel'
            ? [...document.querySelectorAll('#channel-add-btn, #channel-sidebar-add')]
            : [document.getElementById(input.value)],
    ]));
    const error = document.getElementById('visible-controls-error');
    let hidden = new Set();
    let onHide;
    let hydrated = false;
    let deferredRestore;

    function apply(ids) {
        if (!Array.isArray(ids)) {
            if (hydrated) return false;
            ids = [];
        }
        const next = new Set(ids.filter(id => controls.has(id)));
        const focused = document.activeElement;
        const newlyHidden = [...next].filter(id => !hidden.has(id));
        const changed = newlyHidden.length > 0 || [...hidden].some(id => !next.has(id));
        const movedFocus = newlyHidden.some(id => controls.get(id).includes(focused));
        hidden = next;
        document.body.classList.toggle('hide-clear-chat', hidden.has('clear-chat-btn'));
        for (const input of options) {
            const hide = hidden.has(input.value);
            input.checked = !hide;
            for (const control of controls.get(input.value)) {
                control?.toggleAttribute('data-hidden-control', hide);
            }
        }
        if (movedFocus) document.getElementById('settings-toggle').focus({ preventScroll: true });
        if (newlyHidden.length) onHide?.(newlyHidden);
        hydrated = true;
        const restore = deferredRestore;
        deferredRestore = null;
        restore?.();
        return changed;
    }

    function afterSettings(restore) {
        if (hydrated) restore();
        else deferredRestore = restore;
    }

    function confirm(requested, actual) {
        const saved = requested.length === actual.length && requested.every(id => actual.includes(id));
        error.textContent = saved ? '' : 'The server did not save your Visible controls changes.';
        if (!saved && (form.closest('.side-panel').inert || !form.closest('.settings-section').open)) {
            window.showActionError('Could not change Visible controls.', error.textContent);
        }
    }

    function setup(save, hideControls) {
        onHide = hideControls;
        function saveHidden(ids) {
            error.textContent = '';
            save({ hidden_controls: ids });
        }
        function showAll() {
            for (const input of options) input.checked = true;
            saveHidden([]);
        }
        document.getElementById('visible-controls-show-all').addEventListener('click', showAll);
        form.addEventListener('change', event => {
            if (options.includes(event.target)) {
                saveHidden(options.filter(input => !input.checked).map(input => input.value));
            }
        });
    }

    window.VisibleControls = { afterSettings, apply, confirm, setup };
})();
