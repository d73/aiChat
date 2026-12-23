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
        '.chat-bubble': ':is(#messages,#jobs-conv-message-content) .chat-bubble',
        '.message.self .chat-bubble': ':is(#messages,#jobs-conv-message-content) .message.self .chat-bubble',
        '.msg-text': ':is(#messages,#jobs-conv-message-content) .msg-text',
        '#chat-composer': '#chat-composer',
        '.delete-target': '#messages.delete-mode .delete-target',
        '#delete-bar': '#chat-composer #delete-bar > div',
        '.delete-bar-cancel': '#chat-composer #delete-bar .delete-bar-cancel',
        '.delete-bar-confirm': '#chat-composer #delete-bar .delete-bar-confirm',
        '#input': '#input',
        '.job-card': '#jobs-panel .job-card',
        '.job-card.idle': '#jobs-panel .job-card:not(:hover,.needs-you,.job-card-attention)',
        '.ui-pill': '#agent-status .status-pill, .jobs-conv-header .job-detail-pill, #mention-toggles .mention-all-toggle, #recipient-picker .mention-toggle',
        '.status-pill': '#agent-status .status-pill:not(:hover,.working)',
        '.status-label': '#agent-status .status-pill .status-label',
        '.ui-send': '#chat-composer .send-group:not(.inactive) :is(#send,.send-clock):enabled',
        '#send': '#send',
    }));
    // xterm adds its own .terminal inside our pane. Paint the outer layer only.
    const terminalSurface = '.tile .terminal:where(:not(.xterm))';
    const gridTargets = new Map(Object.entries({
        '.topbar': '.topbar',
        '.tab': '.topbar .tab',
        '.grid': '.grid',
        '.tile': '.tile',
        '.tile-head': '.tile-head',
        '.terminal': terminalSurface,
        '.managed-view': '.managed-view',
        '.team-wizard': '.team-wizard',
        '.team-wizard main': '.team-wizard main',
        '.mast': '.team-wizard .mast',
        '.rail': '.team-wizard .rail',
        '.sheet': '.team-wizard .sheet',
        '.foot': '.team-wizard .foot',
    }));
    // Public role names resolve to trusted selectors. A document may contain
    // multiple products, including the embedded builder and settings workspace.
    const products = {
        termgrid: [
            '.topbar, .grid, .managed-view',
            '.topbar', '.grid .tile', '.grid, .managed-view',
            ':is(.topbar,.managed-view,.grid) :is(button,input,textarea,select)',
        ],
        teambuilder: [
            '.team-wizard, .builder-home',
            '.team-wizard .mast, .team-wizard .wrap > .row',
            '.team-wizard .rail, .builder-home', '.team-wizard .sheet, .team-wizard .wrap > main',
            ':is(.team-wizard,.builder-home) :is(button,input,textarea,select)',
        ],
        settings: [
            '.suite-settings', '.suite-settings > aside > header', '.suite-settings > aside',
            '.suite-settings > .suite-page', '.suite-settings :is(button,input,textarea,select)',
        ],
        aichat: [
            '#app', '#app > header', '#channel-sidebar, .side-panel',
            '#messages, #timeline, #main-job-view',
            // Selected mention pills keep their agent or group highlight over pack control colors.
            '#app > header :is(button,input,select), :is(#chat-composer,#recipient-picker) :is(button,input,textarea,select)' +
                ':not(:where(.mention-toggle.active,.mention-all-toggle.active,.delete-bar-confirm))',
        ],
        mydash: [
            'body', 'main > header', '.summary > div, .panel, #dashboard-settings',
            'main, .table-wrap', ':is(main,#dashboard-settings) :is(button,input,textarea,select)',
        ],
    };
    const dashboard = typeof dash !== 'undefined' && dash;
    function productRoles(chat, preview) {
        const mounted = chat ? ['aichat'] : dashboard ? ['mydash'] : ['termgrid','teambuilder','settings'];
        const roles = new Map();
        const shared = ['.ui-theme', '.ui-header', '.ui-panel', '.ui-content', '.ui-control'];
        shared.forEach((role, index) => {
            roles.set(role, index ? mounted.map(app => products[app][index]).join(', ') : preview ? '.preview-root.preview-root' : ':root:root');
            for (const app of Object.keys(products)) {
                // Add specificity so an override survives a later shared rule.
                const target = mounted.includes(app) ? ':is(' + products[app][index] + '):not(:root)' : ':not(*)';
                roles.set('.app-' + app + ' ' + role, target);
            }
        });
        roles.set('.ui-heading', chat
            ? '#channel-sidebar .channel-sidebar-header, .side-panel .side-panel-title'
            : dashboard ? ':not(*)' : '.team-wizard :is(h1,h2,.mast strong), .builder-home h1, .suite-settings h2, .tile-head');
        roles.set('.ui-field', chat
            ? '#chat-composer #input, #app .settings-section :is(input,select,textarea)'
            : dashboard ? ':not(*)' : ':is(.team-wizard,.suite-settings,.builder-home) :is(input,select,textarea,button):not(#theme-packs *)');
        return roles;
    }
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
    // Geometry is limited to decorative components. The terminal, layout
    // containers, hit targets and positioning never accept arbitrary CSS.
    const families = new Map([
        ['workspace', '"Workspace Sans", "Segoe UI", sans-serif'],
        ['system', 'system-ui, sans-serif'],
        ['mono', '"Workspace Mono", Consolas, monospace'],
        ['serif', 'Georgia, serif'],
    ]);
    const shadows = new Map([
        ['none', 'none'], ['soft', '0 2px 5px #00142512'], ['raised', '0 4px 12px #27164824'],
    ]);
    const cards = ['.job-card', '.chat-bubble', '.message.self .chat-bubble'];
    const skinRules = new Map([
        ['--ui-sans', [['.ui-theme'], families]],
        ['--ui-shadow', [['.ui-theme'], shadows]],
        ['--ui-lift', [['.ui-theme'], shadows]],
        ['--ui-panel', [['.ui-theme'], /^(?:[0-9]|1[0-9]|20)px$/]],
        ['--ui-corner', [['.ui-theme'], /^(?:[0-9]|1[0-2])px$/]],
        ['font-family', [['.ui-heading', '.msg-text'], families]],
        ['box-shadow', [cards, shadows]],
        ['border-width', [cards, /^[0-2]px$/]],
        ['padding', [cards, /^(?:[4-9]|1[0-4])px$/]],
        ['border-radius', [[...cards, '.ui-field', '.ui-pill'], /^(?:[0-9]|1[0-9]|20)px$/]],
    ]);
    function decorate(style, names, key, raw) {
        const [allowed, values] = skinRules.get(key);
        const value = values instanceof Map ? values.get(raw) : values.test(raw) && raw;
        if (!value || !names.every(name => allowed.includes(name))) {
            throw Error('Unsupported skin value or target for ' + key);
        }
        style.setProperty(key, value, 'important');
    }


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

    // These are the only surfaces on which a pack can create an image layer.
    // The editor reads this same catalogue from its embedded compiler.
    const surfaces = new Map([
        ['termgrid', [0, 'Whole TermGrid', 'body:has(.grid)']],
        ['terminals', [0, 'Terminal panes', terminalSurface]],
        ['tabs', [0, 'Top bar', '.topbar']],
        ['captions', [0, 'Pane headers', '.tile .tile-head']],
        ['teambuilder', [1, 'Whole Team Builder', ':is(.team-wizard,body:has(>.builder-home):not(:has(.team-wizard)))']],
        ['form', [1, 'Form', '.team-wizard .sheet']],
        ['steps', [1, 'Step rail', '.team-wizard .rail']],
        ['builder', [1, 'Header', '.team-wizard .mast']],
        ['room', [2, 'Whole chat', '#app']],
        ['conversation', [2, 'Conversation', '#app #timeline']],
        ['channels', [2, 'Channels', '#app #channel-sidebar']],
        ['details', [2, 'Right panel', '#app .side-panel']],
        ['composer', [2, 'Message composer', '#app #chat-composer']],
        ['header', [2, 'Header', '#app > header']],
    ]);
    function terminalOpacity(value) {
        const rgb = /^rgb\(\s*(\d{1,3})\s+(\d{1,3})\s+(\d{1,3})\s*\/\s*(\d{1,3}(?:\.\d+)?)%\s*\)$/i.exec(value);
        if (!rgb || rgb.slice(1, 4).some(channel => Number(channel) > 255) || Number(rgb[4]) > 100) {
            throw Error('Use #rrggbb or rgb(14 18 28 / 80%) for --terminal-background.');
        }
        return Number(rgb[4]);
    }
    function readLayer(body) {
        const fields = new Map();
        for (const part of body.split(';')) {
            if (!part.trim()) continue;
            const pair = /^\s*(background-image|--fit|--opacity|--blur)\s*:\s*(\S+)\s*$/.exec(part);
            if (!pair || fields.has(pair[1])) throw Error('Invalid or duplicate background setting.');
            fields.set(pair[1], pair[2]);
        }
        const image = fields.get('background-image');
        const fit = fields.get('--fit') || 'fill';
        const opacity = (fields.get('--opacity') || '65').replace(/%$/, '');
        const blur = fields.get('--blur') || '0';
        if (!/^@\d+@$/.test(image) || !['fill','fit','stretch','tile'].includes(fit) ||
            !/^(?:100|[1-9]?\d)$/.test(opacity) || !/^(?:2[0-4]|1?\d)$/.test(blur)) {
            throw Error('Use an embedded picture, a valid fit, opacity 0–100 and blur 0–24.');
        }
        return {image, fit, opacity, blur};
    }
    function drawLayers(sheet, layers, images, sharedChatImage) {
        const rule = text => sheet.insertRule(text, sheet.cssRules.length);
        // Zero specificity keeps the tint as a fallback. Explicit theme
        // backgrounds retain their full alpha range, including opaque colors.
        const tint = (selector, alpha, color = 'var(--bg,#151921)') => {
            rule(':where(' + selector + '){background-color:rgb(from ' +
                color + ' r g b / ' + alpha + ')!important;background-image:none!important}');
        };
        if (layers.has('termgrid')) {
            tint('.grid', 0.08);
            tint('.grid .tile', 0.22);
            tint('.tile .managed-view,' + terminalSurface, 0.26);
            tint('.topbar,.tile-head', 0.8);
            // Signal xterm to let the pane background show through its canvas.
            rule(':where(body .grid ' + terminalSurface + '){background-image:linear-gradient(transparent,transparent)!important}');
        }
        if (layers.has('teambuilder')) {
            rule('#team-panel > dialog.team-wizard{position:relative}');
            tint('.team-wizard :is(.guide,.wrap,.shell,.wrap > main)', 0.08);
            tint('.team-wizard .sheet,body > .builder-home', 0.32);
            tint('.team-wizard .rail', 0.52);
            tint('.team-wizard :is(.mast,.foot)', 0.8);
        }
        const room = layers.has('room') || sharedChatImage;
        if (layers.has('room')) {
            rule(':where(#app > #content-area){background:transparent!important}');
            tint('#app > :is(header,#channel-bar,#session-bar)', 0.8);
        }
        if (room) {
            tint('#timeline,#main-job-view', 0.12);
            tint('#channel-sidebar,.side-panel', 0.52);
            tint('#chat-composer,.side-panel-header', 0.8);
            // Narrow sidebars overlap text in the conversation.
            rule('@media(max-width:950px){:where(#channel-sidebar,.side-panel){background-color:rgb(from var(--bg,#151921) r g b / 0.94)!important}}');
        }
        if (room || layers.has('conversation')) tint('#messages', 0.16);
        if (room || layers.has('conversation') || layers.has('details')) {
            tint(':is(#messages,#jobs-conv-message-content) .chat-bubble:not(.direct-mention,.direct-mention > *)', 0.95,
                'color-mix(in srgb,var(--bubble-color,var(--text-dim,#888)) 10%,var(--bg-msg,var(--bg,#151921)))');
            tint('#jobs-panel .job-card:not(:hover,.needs-you,.job-card-attention)', 0.88);
        }
        // Always put local layers above the room wallpaper. No user CSS is
        // interpolated into selectors, positioning, or filter functions.
        for (const [name, [, , target]] of surfaces) {
            if (!layers.has(name)) continue;
            const {image, fit, opacity, blur} = layers.get(name);
            const size = {fill:'cover', fit:'contain', stretch:'100% 100%', tile:'auto'}[fit];
            // Keep existing absolute, sticky and fixed positioning. xterm uses
            // background-image presence as the signal for a transparent canvas.
            rule(':where(' + target + '){position:relative}');
            const base = name === 'terminals' ? 'linear-gradient(transparent,transparent)' : 'none';
            rule(target + '{isolation:isolate}');
            rule(':where(' + target + '){background-image:' + base + '!important}');
            const index = sheet.insertRule(target + '::before{}', sheet.cssRules.length);
            const style = sheet.cssRules[index].style;
            style.cssText = 'content:"";position:absolute;inset:0;pointer-events:none;z-index:-1;' +
                'border-radius:inherit;background-position:center;';
            style.clipPath = 'inset(0)';
            // The terminal wallpaper spans the window, including the tabs.
            // Extend only the wallpaper behind the tabs, keeping content in place.
            if (name === 'teambuilder') {
                rule('#team-panel > .team-wizard::before{top:calc(100% - 100vh)}');
            } else if (name === 'room') {
                // The iframe clips the excess. Standalone chat has no host height.
                style.top = 'min(0px, calc(100vh - var(--workspace-height, 100vh)))';
            }
            style.backgroundImage = images[Number(image.slice(1,-1))];
            style.backgroundSize = size;
            style.backgroundRepeat = fit === 'tile' ? 'repeat' : 'no-repeat';
            style.opacity = String(Number(opacity) / 100);
            if (Number(blur)) style.filter = 'blur(' + blur + 'px)';
        }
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


    function compile(source, preview = null) {
        const forChat = preview ? preview === 'chat' : chat;
        const roles = productRoles(forChat, preview);
        const layers = new Map();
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
        const contentRules = [];
        let contentImage = '';
        let appOverride = false;
        let paneOpacity = 100;
        const local = forChat ? targets : dashboard ? new Map() : gridTargets;
        // Only embedded image tokens are shareable. Resolve forward references
        // without passing arbitrary var() expressions to the browser.
        const sharedImages = new Map();
        const sharedKey = /^--wallpaper(?:-\d+)?$/;
        for (const match of flat.matchAll(rules)) {
            if (match[1].trim() !== '.ui-theme') continue;
            for (const field of match[2].split(';')) {
                const pair = /^\s*(--wallpaper(?:-\d+)?)\s*:\s*(@\d+@)\s*$/.exec(field);
                if (!pair) continue;
                if (sharedImages.has(pair[1])) throw Error('Duplicate wallpaper variable ' + pair[1]);
                sharedImages.set(pair[1], pair[2]);
            }
        }
        for (const match of flat.matchAll(rules)) {
            end = match.index + match[0].length;
            const names = match[1].split(',').map(part => part.trim());
            if (names.some(name => name.startsWith('.wallpaper-'))) {
                const settings = readLayer(match[2].replace(/var\((--wallpaper(?:-\d+)?)\)/g,
                    (token, key) => sharedImages.get(key) || token));
                for (const selector of names) {
                    const name = /^\.wallpaper-([a-z]+)$/.exec(selector)?.[1];
                    if (!surfaces.has(name) || layers.has(name)) throw Error('Unknown or duplicate background panel.');
                    layers.set(name, settings);
                }
                continue;
            }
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
            let hasSharedImage = false;
            for (const declaration of match[2].split(';')) {
                if (!declaration.trim()) continue;
                const colon = declaration.indexOf(':');
                const key = declaration.slice(0, colon).trim();
                const raw = declaration.slice(colon + 1).trim();
                if (names.length === 1 && names[0] === '.ui-theme' && sharedKey.test(key)) {
                    if (sharedImages.get(key) !== raw) throw Error('Use an embedded picture for ' + key);
                    hasSharedImage = true;
                    continue;
                }
                if (skinRules.has(key)) {
                    decorate(style, names, key, raw);
                    continue;
                }
                if (terminalColors.has(key) && names.every(name => name === '.terminal')) {
                    const hex = /^#[0-9a-f]{6}$/i.test(raw);
                    if (key === '--terminal-background') {
                        paneOpacity = hex ? 100 : terminalOpacity(raw);
                        style.setProperty('background-color', raw, 'important');
                    } else if (!hex) {
                        throw Error('Use six-digit hex for ' + key);
                    }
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
            if (forChat && style.backgroundImage) {
                const override = names.includes('.app-aichat .ui-content');
                const shared = names.some(name => ['.ui-content', '#timeline', '#main-job-view'].includes(name));
                if ((override || shared) && style.backgroundImage.includes('url(')) {
                    contentRules.push(style);
                }
                if (override || (!appOverride && shared)) {
                    contentImage = style.backgroundImage;
                    appOverride = override;
                }
            }
            if (!style.length && !hasSharedImage) throw Error('Each rule needs at least one decoration.');
        }
        if (!end || flat.slice(end).trim()) throw Error('Expected CSS rules. Download the example to get started.');
        // Paint embedded artwork once, including its gradient layers. Child
        // surfaces reveal the same crop as panels open, close or resize.
        if (contentImage.includes('url(')) {
            // The legacy image moves to the common parent. Keep explicit
            // colors and any separate child images on their original elements.
            for (const style of contentRules) style.removeProperty('background-image');
            const workspace = sheet.insertRule('#app #content-area {}', sheet.cssRules.length);
            const style = sheet.cssRules[workspace].style;
            style.setProperty('background-image', contentImage, 'important');
            style.setProperty('background-size', 'cover', 'important');
            style.setProperty('background-position', 'center', 'important');
        }
        for (const name of layers.keys()) {
            if (dashboard || (surfaces.get(name)[0] === 2) !== forChat) layers.delete(name);
        }
        drawLayers(sheet, layers, images, contentImage.includes('url('));
        if (!forChat && !dashboard) {
            // Managed conversations live inside a terminal wrapper. Only the
            // visible view paints its fill, even when the CLI palette is opaque.
            const clear = ['.grid .tile > .terminal:has(> .managed-view)'];
            if (paneOpacity < 100) {
                clear.push('.grid:has(.tile > .terminal)', '.grid .tile:has(> .terminal)');
            } else {
                clear.push('.grid:has(.managed-view)', '.grid .tile:has(.managed-view)');
            }
            sheet.insertRule(clear.join(',') + '{background-color:transparent!important}', sheet.cssRules.length);
        }
        sheet.themeMode = themeMode(source);
        sheet.wallpapers = [...new Set(images.map(url => url.slice(url.search(/data:/i)).replace(/["']?\s*\)$/, '')))];
        sheet.packSource = css; // Keep comments and filenames out of cross-frame messages.
        return sheet;
    }

    const key = (chat ? 'aichat' : dash ? 'mydash' : 'termgrid') + '-theme-packs-v1';
    // Emit portable, validated packs. Embedded chat and the offline editor use
    // the same rules as the host, without access to the preset catalogue.
    const skins = {
        Graphite: { font: 'workspace', title: 'workspace', corner: 4, card: 5, pill: 5, inset: 6, stroke: 0, depth: 'none' },
        Linen: { font: 'system', title: 'serif', corner: 2, card: 1, pill: 3, inset: 11, stroke: 1, depth: 'none' },
        Lagoon: { font: 'system', title: 'system', corner: 10, card: 16, pill: 18, inset: 12, stroke: 1, depth: 'soft' },
        Blueprint: { font: 'mono', title: 'mono', corner: 0, card: 0, pill: 2, inset: 7, stroke: 1, depth: 'none' },
        Iris: { font: 'workspace', title: 'workspace', corner: 12, card: 18, pill: 20, inset: 10, stroke: 1, depth: 'raised' },
    };
    const palettes = {
        Graphite: { canvas:'#111216', paper:'#1b1c23', control:'#292b38', ink:'#eff0fa', muted:'#b5b8cd', line:'#414453', link:'#abb5ff', good:'#80dcc0', bad:'#ff9d9d', self:'#242941' },
        Linen: { canvas:'#fffaf4', paper:'#f5f1ec', control:'#ede5db', ink:'#2c2420', muted:'#65554a', line:'#d5bcac', link:'#aa331a', good:'#306447', bad:'#ad2721', self:'#fbe6da' },
        Lagoon: { canvas:'#ffffff', paper:'#f1f7f8', control:'#d9eeee', ink:'#102d36', muted:'#415f69', line:'#b6ced2', link:'#006b63', good:'#176245', bad:'#ac303d', self:'#d6faf2',
            sidebar:{ canvas:'#00252e', paper:'#00252e', control:'#103e45', ink:'#edfffa', muted:'#afced1', line:'#356169', link:'#86f5df', good:'#98ecc6', bad:'#ffa9b3' } },
        Blueprint: { canvas:'#0e121c', paper:'#171e28', control:'#20303b', ink:'#e1efff', muted:'#afbfcd', line:'#384759', link:'#44e7fc', good:'#72eabb', bad:'#ffb567', self:'#142c39' },
        Iris: { canvas:'#fcf8ff', paper:'#f7efff', control:'#e8dcfa', ink:'#28183e', muted:'#65547c', line:'#d6c5e7', link:'#7032cc', good:'#216949', bad:'#a82552', self:'#efe5ff' },
    };

    function paletteTokens(p) {
        return `--ui-canvas: ${p.canvas}; --ui-paper: ${p.paper}; --ui-control: ${p.control};
    --ui-ink: ${p.ink}; --ui-muted: ${p.muted}; --ui-secondary: ${p.muted};
    --ui-line: ${p.line}; --ui-edge: ${p.muted}; --ui-link: ${p.link};
    --ui-mark: ${p.link}; --accent-ink: ${p.ink}; --ui-good: ${p.good}; --ui-bad: ${p.bad};`;
    }

    function presetCSS({font, title, corner, card, pill, inset, stroke, depth}, p) {
        const side = p.sidebar || p;
        // Only generated presets use this formatter. User CSS can contain image data.
        return `/* Shared */
/* Typography, corner radius, shadows and base colors. */
.ui-theme {
    --ui-sans: ${font}; --ui-corner: ${corner}px; --ui-panel: ${card}px;
    --ui-shadow: ${depth}; --ui-lift: ${depth};
    ${paletteTokens(p)}
}
.ui-heading { font-family: ${title}; }
.ui-field { border-radius: ${corner}px; }
/* Surface and foreground pairs for shared areas. */
.ui-header { --ui-paper: ${p.paper}; --ui-ink: ${p.ink}; }
.ui-content { --ui-canvas: ${p.canvas}; --ui-ink: ${p.ink}; background-image: none; }
.ui-panel { --ui-paper: ${p.paper}; --ui-ink: ${p.ink}; }

/* aiChat */
/* Agent badges, messages and job cards. */
.ui-pill { border-radius: ${pill}px; }
.chat-bubble, .job-card {
    border-radius: ${card}px; padding: ${inset}px;
    border-width: ${stroke}px; box-shadow: ${depth};
}
.msg-text { font-family: ${font}; }
/* Sidebars and selected channel. */
.app-aichat .ui-panel { ${paletteTokens(side)} }
.side-panel-header { background-color: ${side.paper}; color: ${side.ink}; }
.status-pill { background-color: ${p.control}; border-color: ${p.line}; }
.status-label { color: ${p.ink}; }
.channel-sidebar-row.active { background-color: ${side.link}; color: ${side.paper}; }
/* Message input, send button and conversation colors. */
#chat-composer, #input { background-color: ${p.paper}; color: ${p.ink}; }
.ui-send { background-color: ${p.link}; color: ${p.canvas}; }
#delete-bar { background-color: ${p.paper}; color: ${p.ink}; border-color: ${p.line}; }
.delete-bar-cancel { background-color: ${p.control}; color: ${p.ink}; }
.delete-bar-confirm { background-color: ${p.bad}; color: ${p.canvas}; }
.chat-bubble { background-color: ${p.paper}; border-color: ${p.line}; }
.message.self .chat-bubble { background-color: ${p.self}; }
.job-card.idle { background-color: ${side.control}; border-color: ${side.line}; }

/* TermGrid */
/* Background accepts rgb(14 18 28 / 80%) or hex. Other terminal colors use six-digit hex. */
.terminal {
    --terminal-background: ${p.canvas}; --terminal-foreground: ${p.ink};
    --terminal-cursor: ${p.link}; --terminal-selection-background: ${p.control};
}

/* Team Builder */
/* Local palette for the setup window and directory. */
.app-teambuilder .ui-theme { ${paletteTokens(p)} }
`.replace(/([{;]) +(?=[\w-])/g, '$1\n    ').replace(/; }/g, ';\n}');
    }

    function appearance(look) {
        if (!look || !Object.hasOwn(skins, look.skin) || !Object.hasOwn(palettes, look.palette)) {
            throw Error('Unknown skin or palette.');
        }
        return presetCSS(skins[look.skin], palettes[look.palette]);
    }



    const field = document.createElement('dialog');
    field.id = 'theme-packs';
    field.setAttribute('aria-labelledby', 'pack-title');
    field.innerHTML = `
        <div class="pack-row"><strong id="pack-title">Theme packs</strong>
            <button id="pack-close" aria-label="Close theme packs">×</button></div>
        <label for="pack-preset">Look &amp; Feel</label>
        <select id="pack-preset"><option value="">Default</option></select>
        <button id="pack-editor" type="button">
            <svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8">
                <path d="M4 16L17 3Q18 2 19 3L21 5Q22 6 21 7L8 20L3 21Z M15 5L19 9"/>
            </svg>Edit Current Theme</button>
        <strong id="pack-heading">Your Themes</strong>
        <ul id="pack-list" aria-labelledby="pack-heading"></ul>
        ${chat ? '' : '<button type="button" id="pack-import">Import CSS file…</button>'}
        <input type="file" accept=".css" id="pack-file" hidden>
        <div id="pack-mode" aria-live="polite" hidden></div>
        <button id="pack-reset" type="button" hidden>Forget mode choice for this pack</button>
        <div id="pack-status" role="status"></div>
        <div id="pack-preview" class="pack-row" hidden>
            <button id="pack-apply">Install</button><button id="pack-cancel">Cancel</button>
        </div>`;
    document.body.append(field);
    document.addEventListener('click', event => {
        if (!following && event.target.closest('[data-theme-packs]')) field.showModal();
    });
    field.addEventListener('keydown', event => {
        if (event.key !== 'Escape' || field.matches(':modal')) event.stopPropagation();
    });
    // Settings can move and reopen the dialog before a queued close event fires.
    field.addEventListener('pack-open', () => { if (pending) restore(); });
    field.addEventListener('close', () => { if (!field.open && pending) restore(); });
    field.querySelector('#pack-close').onclick = () => field.close();
    const find = id => field.querySelector('#pack-' + id);
    function editorView(standalone) {
        const view = document.createElement(standalone ? 'dialog' : 'section');
        view.className = 'theme-editor-view';
        view.setAttribute('aria-label', 'Theme Editor');
        view.innerHTML = '<div><strong>Theme Editor</strong>' +
            '<button type="button" aria-label="Close Theme Editor">Close</button></div>' +
            '<iframe title="Theme Editor" src="/static/design/Theme-Editor.html"></iframe>';
        // Keyboard events stay inside the editor and its nested preview.
        const frame = view.querySelector('iframe');
        function dismiss(event) {
            if (event.key !== 'Escape' || event.defaultPrevented || view.hidden ||
                frame.contentDocument.querySelector('dialog:modal')) return;
            event.preventDefault();
            view.querySelector('button').click();
        }
        frame.addEventListener('load', () => {
            frame.contentWindow.addEventListener('keydown', dismiss);
            const preview = frame.contentDocument.querySelector('iframe');
            if (preview) {
                const bind = () => preview.contentWindow.addEventListener('keydown', dismiss);
                bind();
                preview.addEventListener('load', bind);
            }
        });
        return view;
    }
    let requestedTheme;
    find('editor').onclick = () => openEditor();
    function openEditor(theme) {
        requestedTheme = theme;
        if (field.matches(':modal')) field.close();
        if (!document.dispatchEvent(new Event('termgrid:open-theme-editor', {cancelable:true}))) return;
        // Standalone chat and builder have no host tab strip.
        const view = editorView(true);
        document.body.append(view);
        view.querySelector('button').onclick = () => view.close();
        view.onclose = () => {
            view.remove();
            if (!field.open && field.isConnected) field.showModal();
        };
        view.showModal();
    }


    const list = find('list');
    const status = find('status');
    status.setAttribute('aria-live', 'assertive');
    const file = find('file');
    if (!chat) find('import').onclick = () => file.click();
    const maxBytes = 10 * 1024 * 1024;
    const preset = find('preset');
    let look = null;
    for (const name of Object.keys(skins)) preset.add(new Option(name, name));
    preset.onchange = () => {
        const name = preset.value;
        const choice = {skin: name, palette: name};
        save('', name ? {look: choice, sheet: compile(appearance(choice))} : null);
    };

    let packs = new Map();
    let active = '';
    let pending;
    let applied;
    let selected;
    let following = false;
    let currentSource = '';
    const root = document.documentElement;
    let paintId = 0;
    let storedSelection;
    let waitingForHost = chat && window.parent !== window;
    // Hidden WebViews may suspend animation frames until selected.
    const loaded = document.readyState === 'complete' ? Promise.resolve()
        : new Promise(resolve => window.addEventListener('load', resolve, {once:true}));
    let pageReady;
    const content = new Promise(resolve => { pageReady = resolve; });
    let deadline;
    function cover() {
        root.setAttribute('data-theme-pending', '');
        clearTimeout(deadline);
        deadline = setTimeout(() => root.removeAttribute('data-theme-pending'), 3000);
    }
    if (root.hasAttribute('data-theme-pending')) cover();
    function mount(sheet) {
        const id = ++paintId;
        const sheets = document.adoptedStyleSheets.filter(item => item !== applied);
        document.adoptedStyleSheets = sheet ? [...sheets, sheet] : sheets;
        applied = sheet;
        currentSource = sheet?.packSource || '';
        if (!waitingForHost && root.hasAttribute('data-theme-pending')) {
            const decoded = (sheet?.wallpapers || []).map(src => {
                const image = new Image();
                image.src = src;
                return image.decode();
            });
            Promise.allSettled([loaded, content, ...decoded]).then(() => {
                if (id !== paintId) return;
                clearTimeout(deadline);
                root.removeAttribute('data-theme-pending');
            });
        }
        if (!chat && !dash) document.dispatchEvent(new Event('termgrid:theme-pack'));
    }
    // Embedded apps recompile the host selection locally. Never replace their
    // standalone library or remember a temporary host preview.
    function sampleColors(css) {
        const token = key => css.match(new RegExp('--' + key + '\\s*:\\s*([^;}]+)'))?.[1];
        return {bg:token('ui-canvas'), text:token('ui-ink'),
            terminal:token('terminal-background'), foreground:token('terminal-foreground')};
    }
    async function choiceSource({skin, file}) {
        if (file) {
            if (!packs.has(file)) throw Error('This theme is no longer available.');
            return packs.get(file) ?? await library('GET', file);
        }
        return skin ? appearance({skin, palette:skin}) : '';
    }
    window.suitePacks = {
        pageReady,
        editorView,
        choices() {
            return [
                {label:'Default', selected:!active && !look},
                ...Object.keys(skins).map(skin => ({label:skin, skin, selected:look?.skin === skin})),
                ...[...packs.keys()].map(file => ({label:file.replace(/\.css$/i,''), file, selected:active === file})),
            ];
        },
        async editChoice(item, signal) {
            const css = await choiceSource(item);
            if (signal.aborted) return;
            if (css) compile(css);
            openEditor({name:item.file || item.label, file:item.file, css});
        },
        removeTheme,
        async previewChoice(item) {
            const css = await choiceSource(item);
            // Both sheets are scoped to the preview shadow trees. Only Apply mounts a live pack.
            const chatSheet = css ? compile(css, 'chat') : null;
            const gridSheet = css ? compile(css, 'grid') : null;
            return {chatSheet, gridSheet, ...sampleColors(css)};
        },
        applyChoice({skin, file}) {
            const look = skin && {skin, palette:skin};
            return save(file || '', look ? {look, sheet:compile(appearance(look))} : null);
        },
        editorTheme() {
            // Both a newly loaded editor and an existing tab read the requested row here.
            if (requestedTheme) {
                const theme = requestedTheme;
                requestedTheme = undefined;
                return theme;
            }
            if (look) return {name: look.skin === look.palette ? look.skin : look.skin + ' Mix', css: appearance(look)};
            return {name: active || 'Default', file: active || undefined, css: active ? packs.get(active) : ''};
        },
        async saveAs(name, css, {overwrite = false} = {}) {
            if (new Blob([css]).size > maxBytes) throw Error('Choose CSS up to 10 MiB.');
            const sheet = compile(css);
            busy(true);
            try {
                const files = await library();
                // Only overwrite an existing user library entry. A preset label
                // or the name of an imported file is never a write target.
                if (overwrite && (!packs.has(name) || !(files.includes(name) || legacy.has(name)))) {
                    throw Error('Theme no longer available. Use Save CSS As to create a copy.');
                }
                const names = [...files, ...packs.keys()];
                const existing = names.find(item => item.toLowerCase() === name.toLowerCase());
                if (existing) {
                    if (!overwrite && !confirm(existing + ' already exists. Replace it?'))
                        throw Error('This theme already exists. Choose another name.');
                    name = existing;
                    if (name === active) {
                        if (!await save(name, {css, sheet})) throw Error(status.textContent);
                        return name;
                    }
                }
                await library('PUT', name, css);
                if (legacy.delete(name)) {
                    localStorage.setItem(key, JSON.stringify({active, look, packs:[...legacy], updated:Date.now()}));
                }
                packs.delete(name);
                packs = new Map([[name, null], ...packs]);
                refresh();
                list.scrollTop = 0;
                return name;
            } finally {
                busy(false);
            }
        },
        currentColors: () => sampleColors(currentSource),
        current: () => currentSource,
        follow(source) {
            if (typeof source !== 'string' || source.length > maxBytes) return;
            if (following && source === currentSource) return;
            waitingForHost = false;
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
        preset.querySelector('[hidden]')?.remove();
        if (active || (look && look.skin !== look.palette)) {
            const custom = new Option(active.replace(/\.css$/i, '') || look.skin + ' / ' + look.palette, ':custom:');
            custom.hidden = custom.disabled = true;
            preset.add(custom);
            preset.value = custom.value;
        } else preset.value = look?.skin || '';
        list.replaceChildren();
        if (!packs.size) list.textContent = 'No saved themes yet.';
        for (const name of packs.keys()) {
            const row = document.createElement('li');
            const label = name.replace(/\.css$/i, '');
            const choose = document.createElement('button');
            choose.type = 'button';
            choose.textContent = name === active ? '✓ Active' : 'Select';
            choose.setAttribute('aria-pressed', String(name === active));
            choose.setAttribute('aria-label', 'Select ' + label);
            choose.onclick = () => save(name);
            const remove = document.createElement('button');
            remove.type = 'button';
            remove.textContent = '×';
            remove.setAttribute('aria-label', 'Remove ' + label);
            remove.onclick = () => removeTheme(name);
            const title = document.createElement('span');
            title.textContent = label;
            row.append(choose, title, remove);
            list.append(row);
        }
        find('preview').hidden = true;
        document.dispatchEvent(new Event('suite-pack-list'));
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
        for (const control of [preset, find('editor'), find('apply'), find('cancel'), ...list.querySelectorAll('button')]) {
            control.disabled = value;
        }
    }

    let revision = 0;
    async function load() {
        const version = ++revision;
        busy(true);
        try {
            storedSelection = localStorage.getItem(key);
            const saved = JSON.parse(storedSelection || '{}');
            if (!saved.active && !saved.look) paint(null);
            legacy = new Map(saved.packs);
            look = saved.look || null;
            if (look) {
                active = '';
                paint(compile(appearance(look)));
                refresh();
            } else if (legacy.has(saved.active)) {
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
                    if (!look && !legacy.has(saved.active)) {
                        active = '';
                        paint(null);
                    }
                    refresh();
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
            const name = !look && next.has(saved.active) ? saved.active : '';
            if (name && !next.get(name)) next.set(name, await library('GET', name));
            if (following || version !== revision) return;
            packs = next;
            active = name;
            paint(savedSheet());
            refresh();
        } catch {
            if (following || version !== revision) return;
            look = null;
            paint(null);
            active = '';
            refresh('Could not restore the theme. Using the built-in appearance.');
        } finally {
            if (version === revision) busy(false);
        }
    }

    async function save(name, preview, remove = null) {
        const version = ++revision;
        busy(true);
        try {
            const next = new Map(packs);
            const remaining = new Map(legacy);
            const css = name ? preview?.css ?? next.get(name) ?? await library('GET', name) : '';
            const sheet = preview?.sheet ?? (name ? compile(css) : null);
            if (!remove && name && (preview || remaining.has(name))) {
                await library('PUT', name, css);
                remaining.delete(name);
            } else if (remove) {
                if (!remaining.has(remove)) await library('DELETE', remove);
                remaining.delete(remove);
                next.delete(remove);
            }
            if (active && !remaining.has(active) && next.has(active)) next.set(active, null);
            if (name) next.set(name, css);
            // A slower theme read must not replace a newer selection on reload.
            if (version !== revision) return;
            localStorage.setItem(key, JSON.stringify({ active: name, look: preview?.look || null, packs: [...remaining], updated: Date.now() }));
            if (following || version !== revision) return;
            look = preview?.look || null;
            storedSelection = localStorage.getItem(key);
            legacy = remaining;
            packs = next;
            active = name;
            paint(sheet);
            refresh();
            return true;
        } catch (error) {
            if (version !== revision) return;
            restore();
            status.textContent = 'Could not save the theme. ' + error.message;
        } finally {
            if (version === revision) busy(false);
        }
    }

    function savedSheet() {
        if (look) return compile(appearance(look));
        return active ? compile(packs.get(active)) : null;
    }

    function restore() {
        paint(savedSheet());
        refresh();
    }

    // Dropped external files still get a preview before replacing an existing file.
    field.ondragover = event => event.preventDefault();
    field.ondrop = event => {
        event.preventDefault();
        if (event.dataTransfer.files.length !== 1 || preset.disabled) return;
        file.files = event.dataTransfer.files;
        file.onchange();
    };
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
            status.textContent = 'Previewing ' + chosen.name + (replacing ? ' over the saved copy.' : '.');
        } catch (error) {
            status.textContent = error.message;
        }
    };
    find('apply').onclick = () => {
        if (pending) save(pending.name || '', pending);
    };
    find('cancel').onclick = restore;
    async function removeTheme(name) {
        if (!packs.has(name) || !confirm('Remove ' + name + ' from Your Themes?')) return;
        const keep = name !== active;
        const mode = selected?.sheet?.themeMode;
        const saved = await save(keep ? active : '', keep && look ? {look, sheet: savedSheet()} : null, name);
        if (!saved) return false;
        if (!keep && !packs.has(name)) {
            try { localStorage.removeItem(key + ':mode:' + JSON.stringify([name, mode])); } catch { /* optional */ }
        }
    }
    function reconcile() {
        if (following || dash) return;
        try {
            if (localStorage.getItem(key) === storedSelection) return;
        } catch { /* load handles blocked storage */ }
        ++paintId;
        selected = null;
        cover();
        // Drop the previous sheet under the cover even if the next fetch stalls.
        document.adoptedStyleSheets = document.adoptedStyleSheets.filter(item => item !== applied);
        applied = null;
        currentSource = '';
        load();
    }
    window.addEventListener('storage', event => {
        if (event.key === key || event.key === null) reconcile();
    });
    window.addEventListener('pageshow', reconcile);
    document.addEventListener('visibilitychange', () => {
        if (!document.hidden) reconcile();
    });
    load();
})();
