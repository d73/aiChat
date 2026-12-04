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
    const menuButton = document.getElementById('room-menu-button');
    const menu = document.getElementById('room-menu-actions');
    const menuSettings = document.getElementById('room-menu-settings');
    const explanation = document.getElementById('visible-controls-recovery');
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
        for (const input of options) {
            const hide = hidden.has(input.value);
            input.checked = !hide;
            for (const control of controls.get(input.value)) {
                control?.toggleAttribute('data-hidden-control', hide);
            }
        }
        explanation.hidden = !hidden.has('settings-toggle');
        if (movedFocus) menuButton.focus({ preventScroll: true });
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

    function setup(save, openSettings, hideControls) {
        onHide = hideControls;
        const roomMenu = menu.parentElement;

        function closeMenu(restoreFocus = false) {
            if (menu.hidden) return;
            menu.hidden = true;
            menuButton.setAttribute('aria-expanded', 'false');
            if (restoreFocus) menuButton.focus({ preventScroll: true });
        }

        menuButton.addEventListener('click', () => {
            if (!menu.hidden) {
                closeMenu(true);
                return;
            }
            menu.hidden = false;
            menuButton.setAttribute('aria-expanded', 'true');
            menuSettings.focus({ preventScroll: true });
        });
        roomMenu.addEventListener('keydown', event => {
            if (event.key !== 'Escape' || menu.hidden) return;
            event.preventDefault();
            event.stopPropagation();
            closeMenu(true);
        });
        roomMenu.addEventListener('focusout', event => {
            if (!roomMenu.contains(event.relatedTarget)) closeMenu();
        });
        document.addEventListener('click', event => {
            if (!roomMenu.contains(event.target)) closeMenu();
        });

        menuSettings.addEventListener('click', () => {
            closeMenu();
            openSettings();
        });
        function saveHidden(ids) {
            error.textContent = '';
            save({ hidden_controls: ids });
        }
        function showAll() {
            for (const input of options) input.checked = true;
            saveHidden([]);
        }
        document.getElementById('room-menu-show-controls').addEventListener('click', () => {
            closeMenu(true);
            showAll();
        });
        document.getElementById('visible-controls-show-all').addEventListener('click', showAll);
        form.addEventListener('change', event => {
            if (options.includes(event.target)) {
                saveHidden(options.filter(input => !input.checked).map(input => input.value));
            }
        });
    }

    window.VisibleControls = { afterSettings, apply, confirm, setup };
})();
