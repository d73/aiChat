/* App-shell alert controls. The shell owns synced UI preference transport. */
'use strict';

window.createAlertControls = function createAlertControls(storageKeys, saveUiPrefs) {
    const SOUND_OPTIONS = [
        { value: 'soft-chime', label: 'Soft Chime' },
        { value: 'bright-ping', label: 'Bright Ping' },
        { value: 'gentle-pop', label: 'Gentle Pop' },
        { value: 'alert-tone', label: 'Alert Tone' },
        { value: 'pluck', label: 'Pluck' },
        { value: 'click', label: 'Click' },
        { value: 'warm-bell', label: 'Warm Bell' },
        { value: 'none', label: 'None' },
    ];
    const DEFAULT_SOUND = 'soft-chime';

    let soundPrefs = {};
    try { soundPrefs = JSON.parse(localStorage.getItem(storageKeys.sounds) || '{}') || {}; } catch (e) {}
    const soundCache = {};

    // Keep the stored 'highlight' value for the original Glow mode.
    function applyAttentionStyle() {
        let v = '';
        try { v = localStorage.getItem(storageKeys.attention_style) || ''; } catch (e) {}
        if (v !== 'full-highlight' && v !== 'flash') v = 'highlight';
        document.documentElement.dataset.attention = v;
        const select = document.getElementById('setting-attention-style');
        if (select) select.value = v;
    }
    function setup() {
        const select = document.getElementById('setting-attention-style');
        if (select) select.addEventListener('change', () => {
            try { localStorage.setItem(storageKeys.attention_style, select.value); } catch (e) {}
            applyAttentionStyle();
            saveUiPrefs();
        });
        applyAttentionStyle();
        // Audio half of "needs attention": same sound list as the per-agent pickers, synced via ui_prefs.
        const sound = document.getElementById('setting-attention-sound');
        if (sound) {
            sound.innerHTML = '';
            for (const opt of [
                { value: 'default', label: 'Use Default' },
                { value: '', label: "Use agent's sound" },
                ...SOUND_OPTIONS,
            ]) {
                const o = document.createElement('option');
                o.value = opt.value;
                o.textContent = opt.label;
                sound.appendChild(o);
            }
            sound.value = attentionSoundChoice();
            sound.addEventListener('change', () => {
                try {
                    if (sound.value) localStorage.setItem(storageKeys.attention_sound, sound.value);
                    else localStorage.removeItem(storageKeys.attention_sound);
                } catch (e) {}
                saveUiPrefs();
                if (sound.value) playAttentionSound('default', sound.value);  // preview
            });
        }
    }
    // '' follows the agent; 'default' follows Default sound; 'none' is silent.
    function attentionSoundChoice() {
        let v = '';
        try { v = localStorage.getItem(storageKeys.attention_sound) || ''; } catch (e) {}
        if (v === 'on') return '';
        if (v === 'off') return 'none';
        return /^[a-z0-9-]{1,40}$/.test(v) ? v : '';
    }
    function playAttentionSound(agentName, choice = attentionSoundChoice()) {
        if (choice === 'none') return;
        if (choice === 'default') playNotificationSound('default');
        else if (choice) playSoundFile(choice);
        else playNotificationSound(agentName);
    }

    function playNotificationSound(sender) {
        const key = sender.toLowerCase();
        const soundName = soundPrefs[key] || soundPrefs['default'] || DEFAULT_SOUND;
        if (soundName === 'none') return;
        playSoundFile(soundName);
    }
    function playSoundFile(soundName) {
        if (!soundCache[soundName]) {
            soundCache[soundName] = new Audio(`/static/sounds/${soundName}.mp3`);
        }
        const audio = soundCache[soundName];
        audio.currentTime = 0;
        audio.play().catch(() => {});  // ignore autoplay policy errors
    }

    function renderSoundSettings(agentConfig, orderedNames = Object.keys(agentConfig)) {
        const container = document.getElementById('sound-settings');
        if (!container) return;
        const focusedAgent = container.contains(document.activeElement) ? document.activeElement.dataset.agent : null;
        container.innerHTML = '';

        // Default sound + per-agent rows
        const agents = ['default', ...orderedNames];
        for (const name of agents) {
            const row = document.createElement('div');
            row.className = 'sound-row';
            row.title = name === 'default'
                ? 'Notification sound for agents without their own choice. Synced across browsers.'
                : 'Notification sound for messages from this agent; "Use default" follows the Default sound. Synced across browsers.';
            const label = document.createElement('span');
            label.className = 'sound-label';
            label.textContent = name === 'default' ? 'Default sound'
                : (agentConfig[name]?.label || name);
            const select = document.createElement('select');
            select.className = 'sound-select';
            select.setAttribute('aria-label', name === 'default' ? label.textContent : label.textContent + ' sound');
            select.dataset.agent = name;
            const currentVal = soundPrefs[name]
                || (name === 'default' ? DEFAULT_SOUND : '');
            for (const opt of SOUND_OPTIONS) {
                const o = document.createElement('option');
                o.value = opt.value;
                o.textContent = opt.label;
                if (currentVal === opt.value) o.selected = true;
                select.appendChild(o);
            }
            // Add "Use default" option for per-agent rows (not the default row)
            if (name !== 'default') {
                const o = document.createElement('option');
                o.value = '';
                o.textContent = 'Use default';
                if (!soundPrefs[name]) o.selected = true;
                select.insertBefore(o, select.firstChild);
            }
            // Preview on change
            select.addEventListener('change', () => {
                const val = select.value;
                soundPrefs[name] = val;
                localStorage.setItem(storageKeys.sounds, JSON.stringify(soundPrefs));
                saveUiPrefs();
                if (val && val !== 'none') playSoundFile(val);
            });
            row.appendChild(label);
            row.appendChild(select);
            container.appendChild(row);
            if (name === focusedAgent) select.focus({ preventScroll: true });
        }
    }

    function refresh() {
        try { soundPrefs = JSON.parse(localStorage.getItem(storageKeys.sounds) || '{}') || {}; } catch (e) { soundPrefs = {}; }
        document.querySelectorAll('.sound-select').forEach(select => {
            const name = select.dataset.agent;
            select.value = soundPrefs[name] || (name === 'default' ? DEFAULT_SOUND : '');
        });
        applyAttentionStyle();
        const attentionSound = document.getElementById('setting-attention-sound');
        if (attentionSound) attentionSound.value = attentionSoundChoice();
    }

    return { setup, refresh, renderSoundSettings, playAttentionSound, playNotificationSound };
};
