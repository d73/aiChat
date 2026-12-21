import test from 'node:test';
import assert from 'node:assert/strict';
import { createVoiceInput } from '../static/composer/voice.js';

test('voice errors preserve drafts and distinguish service denial from permissions', t => {
    let current, message;
    const input = { value: 'draft', focus() {} };
    const button = { dataset: {}, classList: { add() {}, remove() {} }, setAttribute() {} };
    globalThis.document = { getElementById: id => id === 'input' ? input : button };
    globalThis.window = {};
    globalThis.alert = text => { message = text; };
    t.after(() => {
        delete globalThis.document;
        delete globalThis.window;
        delete globalThis.alert;
    });
    const voice = createVoiceInput({ inputId: 'input', buttonId: 'button' });
    voice.toggleVoice();
    assert.match(message, /unavailable.*Win \+ H/);
    window.SpeechRecognition = class {
        start() { current = this; }
        abort() {}
    };
    for (const [error, expected] of [
        ['not-allowed', /microphone permissions/],
        ['service-not-allowed', /service is blocked/],
    ]) {
        voice.toggleVoice();
        current.onerror({ error });
        assert.match(message, expected);
        assert.match(message, /Win \+ H/);
        assert.equal(input.value, 'draft');
    }
});
