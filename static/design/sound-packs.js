// Local clips only. Playback policy stays in the app's existing alert handlers.
(() => {
    const chat = document.currentScript.dataset.app === 'chat';
    const prefix = (chat ? 'aichat' : 'termgrid') + '-sound-v1-';
    const maxBytes = 512 * 1024;
    const dialog = document.createElement('dialog');
    dialog.id = 'sound-packs';
    dialog.setAttribute('aria-labelledby', 'sound-title');
    dialog.innerHTML = `
        <div class="pack-row"><strong id="sound-title">Sound packs</strong>
            <button aria-label="Close sound packs">×</button></div>
        <label for="sound-slot">Replace this sound</label>
        <select id="sound-slot"></select>
        <p id="sound-name"></p>
        <div class="pack-row">
            <button id="sound-choose">Choose clip…</button>
            <input type="file" accept=".mp3,.wav,.ogg" hidden>
            <button id="sound-reset">Restore original</button>
        </div>
        <div role="status"></div>
        <p>MP3, WAV or Ogg Vorbis · up to 512 KiB and 5 seconds. Saved only in this browser for this address.</p>`;
    document.body.append(dialog);
    const slot = dialog.querySelector('select');
    const input = dialog.querySelector('input');
    const status = dialog.querySelector('[role=status]');
    const reset = dialog.querySelector('#sound-reset');
    const clips = new Map();

    function refresh(message = '') {
        const clip = clips.get(slot.value);
        dialog.querySelector('#sound-name').textContent = clip ? clip.name : 'Original sound';
        reset.disabled = !clip;
        status.textContent = message;
    }

    function identify(bytes, name) {
        const tag = (pos, value) => [...value].every((c, i) => bytes[pos + i] === c.charCodeAt(0));
        if (/\.wav$/i.test(name) && tag(0, 'RIFF') && tag(8, 'WAVE')) return 'wav';
        if (/\.ogg$/i.test(name) && tag(0, 'OggS') && tag(27 + bytes[26], '\x01vorbis')) return 'ogg';
        if (/\.mp3$/i.test(name)) {
            let pos = 0;
            if (tag(0, 'ID3')) {
                pos = 10 + bytes.slice(6, 10).reduce((n, b) => n * 128 + b, 0);
            }
            if (bytes[pos] === 255 && (bytes[pos + 1] & 0xe6) === 0xe2) return 'mpeg';
        }
        throw Error('Choose a valid MP3, WAV or Ogg Vorbis clip with a matching extension.');
    }

    async function validate(bytes, name) {
        if (!bytes.length || bytes.length > maxBytes) throw Error('Choose a nonempty clip up to 512 KiB.');
        const type = identify(bytes, name);
        const decoder = new OfflineAudioContext(1, 1, 44100);
        const buffer = await decoder.decodeAudioData(bytes.buffer.slice(0));
        if (!(buffer.duration > 0 && buffer.duration <= 5)) throw Error('Choose a clip up to 5 seconds long.');
        return type;
    }

    const versions = new Map();
    async function read(id) {
        const version = (versions.get(id) || 0) + 1;
        versions.set(id, version);
        clips.delete(id);
        try {
            const saved = JSON.parse(localStorage.getItem(prefix + id));
            if (saved) {
                if (typeof saved.name !== 'string' || typeof saved.data !== 'string' ||
                    saved.data.length > Math.ceil(maxBytes / 3) * 4) throw Error();
                const bytes = Uint8Array.from(atob(saved.data), ch => ch.charCodeAt(0));
                const type = await validate(bytes, saved.name);
                if (versions.get(id) !== version) return;
                clips.set(id, { ...saved, type, bytes });
            }
            if (slot.value === id) refresh();
        } catch {
            if (slot.value === id) refresh('Unable to load this clip. Using the original sound.');
        }
    }

    function register(options) {
        for (const { value, label } of options) {
            if (value === 'none') continue;
            slot.add(new Option(label, value));
            read(value);
        }
    }
    window.localSounds = {
        register,
        get: id => clips.get(id)?.bytes.buffer.slice(0),
        url(id) {
            const clip = clips.get(id);
            return clip ? 'data:audio/' + clip.type + ';base64,' + clip.data : null;
        },
    };
    if (!chat) register([{ value: 'bell', label: 'Terminal bell' }]);
    document.addEventListener('click', event => {
        if (event.target.closest('[data-sound-packs]')) {
            refresh();
            dialog.showModal();
        }
    });
    if (!chat) dialog.addEventListener('pack-open', () => refresh());
    dialog.addEventListener('keydown', event => {
        if (chat || event.key !== 'Escape' || dialog.matches(':modal')) event.stopPropagation();
    });
    dialog.querySelector('button').onclick = () => dialog.close();
    slot.onchange = () => refresh();
    dialog.querySelector('#sound-choose').onclick = () => input.click();
    input.onchange = async () => {
        const [file] = input.files;
        input.value = '';
        if (!file) return;
        const id = slot.value;
        dialog.inert = true;
        try {
            if (file.size > maxBytes) throw Error('Choose a clip up to 512 KiB.');
            const bytes = new Uint8Array(await file.arrayBuffer());
            const type = await validate(bytes, file.name);
            const data = btoa(Array.from(bytes, byte => String.fromCharCode(byte)).join(''));
            const saved = { name: file.name, data };
            localStorage.setItem(prefix + id, JSON.stringify(saved));
            versions.set(id, versions.get(id) + 1);
            clips.set(id, { ...saved, type, bytes });
            refresh('Clip installed.');
        } catch (error) {
            refresh(error.name === 'QuotaExceededError' ? 'Browser storage is full.' :
                error.name === 'EncodingError' ? 'Could not decode this clip.' : error.message);
        } finally {
            dialog.inert = false;
        }
    };
    reset.onclick = () => {
        try {
            localStorage.removeItem(prefix + slot.value);
            read(slot.value);
        } catch { refresh('Could not remove this clip.'); }
    };
    window.addEventListener('storage', event => {
        for (const id of versions.keys()) {
            if (event.key === null || event.key === prefix + id) read(id);
        }
    });
})();
