let stopActiveVoice = null;

export function createVoiceInput({ inputId, buttonId }) {
    let recognition = null;
    let isListening = false;
    let voiceText = '';
    let voiceRestartPending = false;
    let voiceRestartTimer = null;

    function focusComposerInput() {
        const input = document.getElementById(inputId);
        if (!input) return null;
        try {
            input.focus({ preventScroll: true });
        } catch (_) {
            input.focus();
        }
        return input;
    }

    function toggleVoice() {
        if (isListening) {
            stopVoice();
            return;
        }
        if (!('webkitSpeechRecognition' in window) && !('SpeechRecognition' in window)) {
            alert('Speech recognition is unavailable here. On Windows, click the message box and press Win + H.');
            return;
        }
        const micButton = document.getElementById(buttonId);
        if (!micButton || !focusComposerInput()) return;

        // Transfer the microphone before starting another composer, without moving focus back.
        stopActiveVoice?.(false);
        stopActiveVoice = stopVoice;
        // Reserve the recording immediately, including while start/permission is pending.
        isListening = true;
        micButton.classList.add('recording');
        micButton.setAttribute('aria-pressed', 'true');
        micButton.dataset.hint = 'Stop voice typing';
        startVoiceRecognition();
    }

    function scheduleVoiceRestart() {
        clearTimeout(voiceRestartTimer);
        // Avoid restarting the microphone for every keystroke while the user edits.
        voiceRestartTimer = setTimeout(startVoiceRecognition, 250);
    }

    function restartVoiceAfterEdit() {
        const input = document.getElementById(inputId);
        if (!isListening || !input || input.value === voiceText) return;
        voiceText = input.value;
        if (!recognition) {
            scheduleVoiceRestart();
        } else if (!voiceRestartPending) {
            voiceRestartPending = true;
            try { recognition.abort(); } catch (_) { stopVoice(); }
        }
    }

    function startVoiceRecognition() {
        clearTimeout(voiceRestartTimer);
        voiceRestartTimer = null;
        if (!isListening || recognition) return;
        const input = document.getElementById(inputId);
        if (!input) {
            stopVoice(false);
            return;
        }
        const baseText = input.value;
        voiceText = baseText;
        voiceRestartPending = false;

        try {
            const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
            const current = new SpeechRecognition();
            recognition = current;
            current.lang = 'en-GB';
            current.continuous = true;
            current.interimResults = true;

            current.onresult = (e) => {
                if (!isListening || recognition !== current || voiceRestartPending) return;
                // Also protect programmatic edits that did not dispatch an input event.
                if (input.value !== voiceText) {
                    restartVoiceAfterEdit();
                    return;
                }
                const transcript = Array.from(e.results, result => result[0].transcript).join('');
                const separator = baseText && transcript && !/\s$/.test(baseText) && !/^\s/.test(transcript) ? ' ' : '';
                voiceText = baseText + separator + transcript;
                input.value = voiceText;
                input.dispatchEvent(new Event('input', { bubbles: true }));
            };

            current.onerror = (e) => {
                if (!isListening || recognition !== current) return;
                if (e.error === 'no-speech' || e.error === 'aborted') return;
                stopVoice();
                if (e.error === 'not-allowed') {
                    alert('Voice access was denied. Check microphone permissions in your app and system settings. On Windows, try Win + H in the message box.');
                } else if (e.error === 'service-not-allowed') {
                    alert('The speech recognition service is blocked here. On Windows, click the message box and press Win + H.');
                } else {
                    console.error('Speech error:', e.error);
                }
            };

            current.onend = () => {
                if (!isListening || recognition !== current) return;
                recognition = null;
                if (voiceRestartPending) scheduleVoiceRestart();
                else startVoiceRecognition();
            };

            current.start();
        } catch (e) {
            console.error('Speech start failed:', e);
            stopVoice();
        }
    }

    function stopVoice(focus = true) {
        if (stopActiveVoice === stopVoice) stopActiveVoice = null;
        isListening = false;
        clearTimeout(voiceRestartTimer);
        voiceRestartTimer = null;
        voiceRestartPending = false;
        const current = recognition;
        recognition = null;
        const micButton = document.getElementById(buttonId);
        if (micButton) {
            micButton.classList.remove('recording');
            micButton.setAttribute('aria-pressed', 'false');
            micButton.dataset.hint = 'Voice typing (local speech-to-text)';
        }
        // Invalidate this run before abort: its late events must not touch a new run.
        if (current) {
            try { current.abort(); } catch (_) {}
        }
        if (focus) focusComposerInput();
    }

    return { toggleVoice, restartVoiceAfterEdit, stopVoice };
}
