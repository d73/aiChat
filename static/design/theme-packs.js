// Theme packs use ordinary, flat CSS rules. Only compiled declarations reach the page.
(() => {
    const chat = document.currentScript.dataset.app === 'chat';
    const dash = document.currentScript.dataset.app === 'dash';
    const targets = new Map(Object.entries({
        'header': '#app > header',
        '#channel-bar': '#channel-bar',
        '#channel-sidebar': '#channel-sidebar',
        '.channel-sidebar-row.active': '#channel-sidebar .channel-sidebar-row.active',
        '.side-panel': '.side-panel',
        '.side-panel-header': '.side-panel .side-panel-header',
        '#messages': '#messages',
        '#timeline': '#timeline',
        '#main-job-view': '#main-job-view',
        '.chat-bubble': '#messages .chat-bubble',
        '.message.self .chat-bubble': '#messages .message.self .chat-bubble',
        '.msg-text': '#messages .msg-text',
        '#chat-composer': '#chat-composer',
        '#input': '#input',
        '#send': '#send',
    }));
    const gridTargets = new Map(Object.entries({
        '.topbar': '.topbar',
        '.tab': '.topbar .tab',
        '.grid': '.grid',
        '.tile': '.tile',
        '.tile-head': '.tile-head',
        '.terminal': '.tile .terminal',
        '.managed-view': '.managed-view',
        // Accept legacy pack keys without applying them to any element.
        '.team-wizard': ':not(*)',
        '.team-wizard main': ':not(*)',
        '.mast': ':not(*)',
        '.rail': ':not(*)',
        '.sheet': ':not(*)',
        '.foot': ':not(*)',
    }));
    // Only mounted products receive styles from shared packs.
    const products = {
        termgrid: [
            '.topbar, .grid, .managed-view',
            '.topbar', '.grid .tile', '.grid, .managed-view',
            ':is(.topbar,.managed-view,.grid) :is(button,input,textarea,select)',
        ],
        teambuilder: [], // Accept older packs without mounting editor styles.
        settings: [
            '.suite-settings', '.suite-settings > aside > header', '.suite-settings > aside',
            '.suite-settings > .suite-page', '.suite-settings :is(button,input,textarea,select)',
        ],
        aichat: [
            '#app', '#app > header', '#channel-sidebar, .side-panel',
            '#messages, #timeline, #main-job-view',
            // Selected mention pills keep their agent or group highlight over pack control colors.
            '#app > header :is(button,input,select), #chat-composer :is(button,input,textarea,select)' +
                ':not(:where(.mention-toggle.active,.mention-all-toggle.active))',
        ],
        mydash: [
            'body', 'main > header', '.summary > div, .panel, #dashboard-settings',
            'main, .table-wrap', ':is(main,#dashboard-settings) :is(button,input,textarea,select)',
        ],
    };
    const dashboard = typeof dash !== 'undefined' && dash;
    const mounted = chat ? ['aichat'] : dashboard ? ['mydash'] : ['termgrid','settings'];
    const roles = new Map();
    const shared = ['.ui-theme', '.ui-header', '.ui-panel', '.ui-content', '.ui-control'];
    shared.forEach((role, index) => {
        roles.set(role, index ? mounted.map(app => products[app][index]).join(', ') : ':root:root');
        for (const app of Object.keys(products)) {
            // Add specificity so an override survives a later shared rule.
            const target = mounted.includes(app) ? ':is(' + products[app][index] + '):not(:root)' : ':not(*)';
            roles.set('.app-' + app + ' ' + role, target);
        }
    });
    // Rebind aliases at the declaration site. Root-level var() aliases have
    // already resolved by the time a descendant overrides the palette.
    const aliases = new Map([
        ['--ui-canvas', ['--bg']],
        ['--ui-paper', ['--surface', '--paper', '--bg-header', '--bg-input', '--bg-elevated', '--bg-msg']],
        ['--ui-control', ['--control', '--bg-msg-hover']],
        ['--ui-ink', ['--text', '--ink', '--surface-ink']],
        ['--ui-muted', ['--muted', '--text-dim', '--text-system']],
        ['--ui-secondary', ['--text-muted']],
        ['--ui-line', ['--border']],
        ['--ui-edge', ['--border-strong']],
        ['--ui-mark', ['--mark']],
        ['--ui-link', ['--accent']],
        ['--ui-good', ['--ok', '--success']],
        ['--ui-bad', ['--danger', '--error-color']],
    ]);
    const fills = new Map([
        ['.ui-header', '--ui-paper'], ['.ui-panel', '--ui-paper'],
        ['.ui-content', '--ui-canvas'], ['.ui-control', '--ui-control'],
    ]);
    const ansi = 'black red green yellow blue magenta cyan white'.split(' ');
    const terminalColors = new Set(['foreground', 'background', 'selection-background', 'cursor', 'cursor-accent',
        ...ansi, ...ansi.map(name => 'bright-' + name)].map(name => '--terminal-' + name));
    const colors = new Set([...aliases.keys(), '--paper', '--ink', '--mark', '--surface', '--control', '--muted', '--bg', '--bg-header', '--bg-input', '--bg-msg', '--bg-msg-hover',
        '--bg-elevated', '--text', '--text-muted', '--text-dim', '--border', '--accent', '--accent-ink']);
    const properties = new Set(['background', 'background-color', 'background-image', 'color',
        'border-color', 'caret-color', 'accent-color']);
    const functions = /^(?:(?:repeating-)?(?:linear|radial|conic)-gradient|rgba?|hsla?|oklch|oklab|color-mix)$/i;
    const raster = /url\(\s*(["']?)data:image\/(?:png|jpeg|webp|gif);base64,[a-z0-9+/]+=*\1\s*\)/gi;

    // A dedicated comment keeps packs usable as ordinary CSS.
    function themeMode(source) {
        const modes = [...source.matchAll(/\/\*\s*Theme-Mode\s*:\s*([\s\S]*?)\*\//gi)];
        if (!modes.length) return 'both';
        const mode = modes[0][1].trim().toLowerCase();
        if (modes.length !== 1 || !['night', 'day', 'both'].includes(mode)) {
            throw Error('Use one Theme-Mode comment with night, day or both.');
        }
        return mode;
    }

    function compatible(sheet, theme) {
        const mode = ['light', 'day'].includes(theme) ? 'day' : 'night';
        return !sheet || sheet.themeMode === 'both' || sheet.themeMode === mode;
    }

    function modePolicy(storageKey, display) {
        const prompt = document.createElement('dialog');
        prompt.id = 'pack-conflict';
        prompt.setAttribute('aria-labelledby', 'pack-question');
        prompt.innerHTML = '<strong id="pack-question"></strong>' +
            '<p></p><div><button type="button" data-answer="yes">Disable, enable later</button>' +
            '<button type="button" data-answer="no">Keep enabled</button></div>' +
            '<label><input type="checkbox"> Do not ask again</label>';
        document.body.append(prompt);
        const remember = prompt.querySelector('input');
        let current, answer;
        function preference(value) {
            try {
                if (value === null) localStorage.removeItem(current.key);
                else if (value) localStorage.setItem(current.key, value);
                const stored = localStorage.getItem(current.key);
                return ['yes', 'no'].includes(stored) ? stored : null;
            } catch { return null; }
        }
        function render() {
            const paused = answer === 'yes';
            display(paused ? null : current.sheet, current.sheet?.themeMode, paused, Boolean(preference()));
        }
        function choose(value) {
            answer = value;
            if (remember.checked && preference(value) !== value) {
                prompt.querySelector('p').textContent = 'Could not save this preference. Uncheck the box to continue.';
                return;
            }
            prompt.close();
            render();
        }
        prompt.onkeydown = event => event.stopPropagation();
        prompt.oncancel = event => {
            event.preventDefault();
            remember.checked = false;
            choose('no');
        };
        for (const button of prompt.querySelectorAll('button')) {
            button.onclick = () => choose(button.dataset.answer);
        }
        function update(sheet, name, theme, reset = false) {
            const key = storageKey + ':mode:' + JSON.stringify([name, sheet?.themeMode]);
            const mismatch = !compatible(sheet, theme);
            if (reset || key !== current?.key || !mismatch) answer = undefined;
            current = { key, sheet, name, theme };
            if (reset) preference(null);
            if (mismatch) answer ||= preference();
            if (!mismatch || answer) {
                if (prompt.open) prompt.close();
                render();
                return;
            }
            const period = sheet.themeMode === 'night' ? 'day' : 'night';
            const title = name.replace(/\.css$/i, '');
            prompt.querySelector('strong').textContent = 'The ' + title + ' theme does not support ' + period +
                ' mode. Do you want to disable it during the ' + period + '?';
            prompt.querySelector('p').textContent = 'If disabled, it will turn back on automatically in ' + sheet.themeMode + ' mode.';
            remember.checked = false;
            if (!prompt.open) prompt.showModal();
        }
        return {
            update,
            reset() { update(current.sheet, current.name, current.theme, true); },
        };
    }


    function compile(source) {
        const css = source.replace(/\/\*[\s\S]*?\*\//g, '');
        // Keep encoded image bytes out of the declaration splitter. Never allow
        // imports, remote resources, escaped identifiers or free-form selectors.
        if (css.includes('@')) throw Error('Imports and at-rules are not supported.');
        const images = [];
        const flat = css.replace(raster, image => '@' + (images.push(image) - 1) + '@');
        if (flat.length > 32768) throw Error('Limit the CSS to 32 KiB excluding embedded images.');
        if (/[\\!"']/.test(flat) || flat.includes('\0')) throw Error('Use flat rules and embedded PNG, JPEG, WebP or GIF images only.');
        const sheet = new CSSStyleSheet();
        const rules = /\s*([^{}]+)\{([^{}]*)\}/gy;
        let end = 0;
        let contentImage = '';
        let appOverride = false;
        const local = chat ? targets : dashboard ? new Map() : gridTargets;
        for (const match of flat.matchAll(rules)) {
            end = match.index + match[0].length;
            const names = match[1].split(',').map(part => part.trim());
            for (const name of names) {
                if (!roles.has(name) && !targets.has(name) && !gridTargets.has(name)) throw Error('Unsupported selector ' + name.slice(0, 60));
            }
            const selectors = new Set(names.map(name => roles.get(name) || local.get(name)).filter(Boolean));
            // Validate both applications' rules but only mount this application's selectors.
            const index = sheet.insertRule(([...selectors].join(',') || ':not(*)') + '{}', sheet.cssRules.length);
            const style = sheet.cssRules[index].style;
            const paints = new Map();
            for (const name of new Set(names)) {
                if (!fills.has(name.split(' ').at(-1))) continue;
                const paint = sheet.insertRule(roles.get(name) + '{}', sheet.cssRules.length);
                paints.set(name, sheet.cssRules[paint].style);
            }
            for (const declaration of match[2].split(';')) {
                if (!declaration.trim()) continue;
                const colon = declaration.indexOf(':');
                const key = declaration.slice(0, colon).trim();
                const raw = declaration.slice(colon + 1).trim();
                if (terminalColors.has(key) && names.every(name => name === '.terminal')) {
                    if (!/^#[0-9a-f]{6}$/i.test(raw)) throw Error('Use six-digit hex for ' + key);
                    style.setProperty(key, raw, 'important');
                    continue;
                }
                if (colon < 1 || !(properties.has(key) || colors.has(key))) {
                    throw Error('Unsupported property ' + key.slice(0, 60));
                }
                if (raw.length > 1024 || /[^a-z0-9@#%.,+()\s/-]/i.test(raw)) throw Error('Invalid value for ' + key);
                for (const fn of raw.matchAll(/([\w-]+)\s*\(/g)) {
                    if (!functions.test(fn[1])) throw Error('Unsupported CSS function ' + fn[1].slice(0, 60));
                }
                const value = raw.replace(/@(\d+)@/g, (_, n) => images[n]);
                const type = colors.has(key) ? 'color' : key;
                if (key === 'background' && !CSS.supports('color', value) && !CSS.supports('background-image', value)) {
                    throw Error('Use a color or an image for background.');
                }
                if (!CSS.supports(type, value)) throw Error('Invalid value for ' + key);
                const property = key === 'background'
                    ? (CSS.supports('color', value) ? 'background-color' : 'background-image') : key;
                style.setProperty(property, value, 'important');
                for (const alias of aliases.get(key) || []) style.setProperty(alias, value, 'important');
                // A role can paint a surface even when it originally inherited
                // its text or had a transparent background. Preserve rule order.
                for (const [name, paint] of paints) {
                    if (key === fills.get(name.split(' ').at(-1))) paint.setProperty('background-color', value, 'important');
                    if (key === '--ui-ink') paint.setProperty('color', value, 'important');
                    if (key === '--ui-line') paint.setProperty('border-color', value, 'important');
                    if (properties.has(key)) paint.removeProperty(property);
                }
                if (property === 'background-image') {
                    // Replace the built-in dotted grid's small repeat size.
                    style.setProperty('background-size', 'cover', 'important');
                    style.setProperty('background-position', 'center', 'important');
                } else if (key === 'background') {
                    style.setProperty('background-image', 'none', 'important');
                }
            }
            // The app-specific content role outranks shared and legacy selectors.
            if (chat && style.backgroundImage) {
                const override = names.includes('.app-aichat .ui-content');
                if (override || (!appOverride && names.some(name =>
                    ['.ui-content', '#timeline', '#main-job-view'].includes(name)))) {
                    contentImage = style.backgroundImage;
                    appOverride = override;
                }
            }
            if (!style.length) throw Error('Each rule needs at least one decoration.');
        }
        if (!end || flat.slice(end).trim()) throw Error('Expected CSS rules. Download the example to get started.');
        // Paint embedded artwork once, including its gradient layers. Child
        // surfaces reveal the same crop as panels open, close or resize.
        if (contentImage.includes('url(')) {
            const workspace = sheet.insertRule('#app #content-area {}', sheet.cssRules.length);
            const style = sheet.cssRules[workspace].style;
            style.setProperty('background-image', contentImage, 'important');
            style.setProperty('background-size', 'cover', 'important');
            style.setProperty('background-position', 'center', 'important');
            sheet.insertRule(`#app #content-area :is(#timeline,#main-job-view,#messages) {
                background: transparent !important;
            }`, sheet.cssRules.length);
            sheet.insertRule(`#app #content-area :is(#channel-sidebar,.side-panel,#chat-composer) {
                background: color-mix(in srgb, var(--bg) 53%, transparent) !important;
            }`, sheet.cssRules.length);
            // Narrow layouts overlay the conversation. Keep underlying text legible only once.
            sheet.insertRule(`@media (max-width:950px) {
                #app #content-area :is(#channel-sidebar,.side-panel) {
                    background-color: color-mix(in srgb, var(--bg) 94%, transparent) !important;
                }
            }`, sheet.cssRules.length);
        }
        sheet.themeMode = themeMode(source);
        sheet.packSource = css; // Keep comments and filenames out of cross-frame messages.
        return sheet;
    }

    const key = (chat ? 'aichat' : dash ? 'mydash' : 'termgrid') + '-theme-packs-v1';
    const field = document.createElement('dialog');
    field.id = 'theme-packs';
    field.setAttribute('aria-labelledby', 'pack-title');
    field.innerHTML = `
        <div class="pack-row"><strong id="pack-title">Theme packs</strong>
            <button id="pack-close" aria-label="Close theme packs">×</button></div>
        <label for="pack-list">Active theme</label>
        <select id="pack-list"></select>
        <div class="pack-row">
            <button id="pack-import">Preview CSS…</button>
            <input type="file" accept=".css" id="pack-file" hidden>
            <button id="pack-remove">Remove</button>
        </div>
        <div id="pack-mode" aria-live="polite" hidden></div>
        <button id="pack-reset" type="button" hidden>Forget mode choice for this pack</button>
        <div id="pack-status" role="status"></div>
        <div id="pack-preview" class="pack-row" hidden>
            <button id="pack-apply">Install</button><button id="pack-cancel">Cancel</button>
        </div>
        <p>CSS up to 10 MiB with colors, gradients and embedded images. Saved in the app’s local data folder.</p>
        <div class="pack-row">
            <a href="/static/design/Theme-Editor.html" download>Download theme editor</a>
            <a href="/static/design/Default.css" download>Default.css</a>
        </div>
        <a href="/static/design/Aurora.css" download>Aurora.css</a>
        <a href="/static/design/Midnight-Lake.css" download>Download Midnight Lake · Night</a>`;
    document.body.append(field);
    document.addEventListener('click', event => {
        if (!following && event.target.closest('[data-theme-packs]')) field.showModal();
    });
    field.addEventListener('keydown', event => event.stopPropagation());
    field.addEventListener('close', () => { if (pending) restore(); });
    field.querySelector('#pack-close').onclick = () => field.close();
    const find = id => field.querySelector('#pack-' + id);
    const select = find('list');
    const status = find('status');
    status.setAttribute('aria-live', 'assertive');
    const file = find('file');
    const maxBytes = 10 * 1024 * 1024;
    let packs = new Map();
    let active = '';
    let pending;
    let applied;
    let selected;
    let following = false;
    let currentSource = '';
    function mount(sheet) {
        const sheets = document.adoptedStyleSheets.filter(item => item !== applied);
        document.adoptedStyleSheets = sheet ? [...sheets, sheet] : sheets;
        applied = sheet;
        currentSource = sheet?.packSource || '';
        if (!chat && !dash) document.dispatchEvent(new Event('termgrid:theme-pack'));
    }
    // Embedded apps recompile the host selection locally. Never replace their
    // standalone library or remember a temporary host preview.
    window.suitePacks = {
        current: () => currentSource,
        follow(source) {
            if (typeof source !== 'string' || source.length > maxBytes) return;
            if (following && source === currentSource) return;
            following = true;
            policy.update(null, '', document.documentElement.dataset.theme);
            try { mount(source ? compile(source) : null); }
            catch { mount(null); }
        },
    };
    const policy = modePolicy(key, (sheet, mode, paused, remembered) => {
        const label = find('mode');
        label.hidden = !mode;
        label.textContent = ({ both: 'Day and night', day: 'Day only', night: 'Night only' }[mode] || '')
            + (paused ? ' · Disabled until ' + mode + ' mode returns' : '');
        find('reset').hidden = !remembered;
        if (!following) mount(sheet);
    });
    find('reset').onclick = () => policy.reset();
    function paint(sheet, name = active) {
        selected = { sheet, name };
        policy.update(sheet, name, document.documentElement.dataset.theme);
    }
    new MutationObserver(() => {
        if (!following && selected) paint(selected.sheet, selected.name);
    }).observe(document.documentElement, { attributeFilter: ['data-theme'] });

    function refresh(message = '') {
        pending = null;
        select.replaceChildren(new Option('Built-in appearance', ''));
        for (const name of packs.keys()) select.add(new Option(name, name));
        select.value = active;
        find('remove').disabled = !active;
        find('preview').hidden = true;
        status.textContent = message;
    }

    // Only the selection and unmigrated legacy packs live in browser storage.
    let legacy = new Map();
    let termgridToken;
    window.suitePacks.connect = token => { termgridToken = token; };
    async function library(method = 'GET', name, body) {
        const path = name === undefined ? '' : '/file?name=' + encodeURIComponent(name);
        const headers = chat ? { 'X-Session-Token': window.__SESSION_TOKEN__ || '' }
            : { 'X-Termgrid-Token': termgridToken || '' };
        const response = await fetch('/api/theme-packs' + path, { method, headers, body, cache: 'no-store' });
        if (!response.ok) throw Error('Could not access the local theme folder.');
        return response.json();
    }

    function busy(value) {
        for (const control of [select, find('import'), find('apply'), find('cancel')]) {
            control.disabled = value;
        }
        find('remove').disabled = value || !active;
    }

    let revision = 0;
    async function load() {
        const version = ++revision;
        busy(true);
        try {
            const saved = JSON.parse(localStorage.getItem(key) || '{}');
            legacy = new Map(saved.packs);
            if (legacy.has(saved.active)) {
                packs = new Map(legacy);
                active = saved.active;
                paint(compile(packs.get(active)));
                refresh();
            }
            if (dash) return;
            let files;
            try {
                files = await library();
            } catch {
                if (!following && version === revision) {
                    status.textContent = 'Could not load local theme files. Check the app server.';
                }
                return;
            }
            if (following || version !== revision) return;
            const next = new Map(legacy);
            for (const name of files) {
                next.set(name, null);
                legacy.delete(name);
            }
            const name = next.has(saved.active) ? saved.active : '';
            if (name && !next.get(name)) next.set(name, await library('GET', name));
            if (following || version !== revision) return;
            packs = next;
            active = name;
            paint(active ? compile(packs.get(active)) : null);
            refresh();
        } catch {
            if (following || version !== revision) return;
            paint(null);
            active = '';
            refresh('Could not restore the theme. Using the built-in appearance.');
        } finally {
            if (version === revision) busy(false);
        }
    }

    async function save(name, preview, remove = false) {
        const version = ++revision;
        busy(true);
        try {
            const next = new Map(packs);
            const remaining = new Map(legacy);
            const css = name ? preview?.css ?? next.get(name) ?? await library('GET', name) : '';
            const sheet = name ? preview?.sheet ?? compile(css) : null;
            if (preview || remaining.has(name)) {
                await library('PUT', name, css);
                remaining.delete(name);
            } else if (remove) {
                if (!remaining.has(active)) await library('DELETE', active);
                remaining.delete(active);
                next.delete(active);
            }
            if (active && !remaining.has(active) && next.has(active)) next.set(active, null);
            if (name) next.set(name, css);
            localStorage.setItem(key, JSON.stringify({ active: name, packs: [...remaining], updated: Date.now() }));
            if (following || version !== revision) return;
            legacy = remaining;
            packs = next;
            active = name;
            paint(sheet);
            refresh();
        } catch (error) {
            select.value = active;
            status.textContent = 'Could not save the theme. ' + error.message;
        } finally {
            if (version === revision) busy(false);
        }
    }

    function restore() {
        paint(active ? compile(packs.get(active)) : null);
        refresh();
    }

    select.onchange = () => save(select.value);
    find('import').onclick = () => file.click();
    file.onchange = async () => {
        const [chosen] = file.files;
        file.value = '';
        if (!chosen) return;
        restore();
        try {
            if (!/\.css$/i.test(chosen.name) || chosen.size > maxBytes) throw Error('Choose a CSS file up to 10 MiB.');
            const css = await chosen.text();
            if (!field.open) return;
            const sheet = compile(css);
            pending = { name: chosen.name, css, sheet };
            paint(sheet, chosen.name);
            const replacing = packs.has(chosen.name);
            find('apply').textContent = replacing ? 'Replace' : 'Install';
            find('preview').hidden = false;
            find('remove').disabled = true;
            status.textContent = 'Previewing ' + chosen.name + (replacing ? ' over the saved copy.' : '.');
        } catch (error) {
            status.textContent = error.message;
        }
    };
    find('apply').onclick = () => {
        save(pending.name, pending);
    };
    find('cancel').onclick = restore;
    find('remove').onclick = async () => {
        if (!active || !confirm('Remove ' + active + ' from the local theme folder?')) return;
        const removed = active;
        const mode = selected.sheet?.themeMode;
        await save('', null, true);
        if (!active) {
            try { localStorage.removeItem(key + ':mode:' + JSON.stringify([removed, mode])); } catch { /* optional */ }
        }
    };
    window.addEventListener('storage', event => {
        if (!following && (event.key === key || event.key === null)) load();
    });
    load();
})();
