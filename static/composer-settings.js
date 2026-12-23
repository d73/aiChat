// Store the pair atomically so a remote update never leaves duplicate bindings.
window.ComposerSettings = (() => {
    const defaults = ['Enter', 'Shift+Enter'];
    const presets = [...defaults, 'Ctrl+Enter', 'Alt+Enter'];
    const fields = ['setting-send-key', 'setting-newline-key'].map(id => document.getElementById(id));
    const picker = document.getElementById('setting-attention-color');
    let pair = defaults.slice(), hosted;

    function read(key) {
        try { return localStorage.getItem(UI_PREF_STORAGE[key]); } catch { return null; }
    }

    function save(key, value) {
        try { localStorage.setItem(UI_PREF_STORAGE[key], value); } catch { return; }
        saveUiPrefs();
    }

    function paint(color) {
        picker.value = color;
        const rgb = color.slice(1).match(/../g).map(hex => parseInt(hex, 16) / 255)
            .map(c => c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
        const luminance = rgb[0] * 0.2126 + rgb[1] * 0.7152 + rgb[2] * 0.0722;
        const style = document.documentElement.style;
        style.setProperty('--attention-color', color);
        style.setProperty('--attention-ink', luminance > 0.179 ? 'black' : 'white');
    }

    function chord(e) {
        return (e.ctrlKey ? 'Ctrl+' : '') + (e.shiftKey ? 'Shift+' : '') +
            (e.altKey ? 'Alt+' : '') + 'Enter';
    }

    function render() {
        fields.forEach((field, i) => {
            field.replaceChildren(...presets.map(key => new Option(key, key)));
            if (!presets.includes(pair[i])) field.add(new Option(pair[i], pair[i]));
            field.add(new Option('Custom…', 'custom'));
            field.value = pair[i];
        });
        for (const id of ['send', 'job-send']) {
            const button = document.getElementById(id);
            button.dataset.hint = 'Send (' + pair[0] + ')';
            button.setAttribute('aria-keyshortcuts', pair[0].replace('Ctrl+', 'Control+'));
        }
        document.getElementById('shortcut-hints').textContent =
            pair[0] + ' to send · ' + pair[1] + ' for newline';
    }

    function refresh() {
        const color = read('attention_color');
        paint(/^#[0-9a-f]{6}$/i.test(color) ? color : '#fbbf24');
        const keys = (hosted || read('composer_shortcuts'))?.split('|');
        pair = keys?.length === 2 && keys[0] !== keys[1] &&
            keys.every(key => /^(Ctrl\+)?(Shift\+)?(Alt\+)?Enter$/.test(key)) ? keys : defaults.slice();
        render();
    }

    function assign(index, key) {
        if (pair[1 - index] === key) pair[1 - index] = pair[index];
        pair[index] = key;
        render();
        save('composer_shortcuts', pair.join('|'));
    }

    function capture(field, index) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'shortcut-capture';
        button.textContent = 'Press Enter + modifiers…';
        button.setAttribute('aria-label', field.labels[0].textContent + ' shortcut. Press Escape to cancel.');
        field.value = pair[index];
        field.hidden = true;
        field.after(button);
        const cancel = () => finish(false);
        function finish(restore) {
            button.removeEventListener('blur', cancel);
            button.remove();
            field.hidden = false;
            if (restore) field.focus();
        }
        button.addEventListener('blur', cancel, { once: true });
        button.addEventListener('keydown', e => {
            if (e.key === 'Tab') return;
            e.stopPropagation();
            e.preventDefault();
            if (e.key === 'Escape') finish(true);
            if (e.key === 'Enter' && !e.metaKey && !e.isComposing && !e.repeat) {
                assign(index, chord(e));
                finish(true);
            }
        });
        button.focus();
    }

    function enter(event, input, send) {
        event.preventDefault();
        if (event.metaKey) return;
        const key = chord(event);
        if (key === pair[0]) {
            if (!event.repeat) send();
        } else if (key === pair[1]) {
            input.setRangeText('\n', input.selectionStart, input.selectionEnd, 'end');
            input.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertLineBreak' }));
        }
    }

    fields.forEach((field, i) => field.addEventListener('change', () => {
        if (field.value === 'custom') capture(field, i);
        else assign(i, field.value);
    }));
    picker.addEventListener('input', () => paint(picker.value));
    picker.addEventListener('change', () => save('attention_color', picker.value));
    document.getElementById('setting-attention-color-reset').addEventListener('click', () => {
        paint('#fbbf24');
        save('attention_color', picker.value);
    });
    refresh();
    return { refresh, enter, host(value) {
        hosted = value;
        refresh();
        const first = fields[0].closest('.settings-field');
        first.previousElementSibling.hidden = true;
        for (const field of fields) field.closest('.settings-field').hidden = true;
        return pair.join('|');
    } };
})();
