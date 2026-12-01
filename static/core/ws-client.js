export function buildWebSocketURL(location, { path = '/ws', token } = {}) {
    const origin = new URL(location.origin);
    if (origin.protocol !== 'http:' && origin.protocol !== 'https:') {
        throw new TypeError('WebSocket requires an HTTP or HTTPS page');
    }
    const url = new URL(path, origin);
    if (url.origin !== origin.origin || url.username || url.password || url.hash) {
        throw new TypeError('WebSocket endpoint must stay on the page origin and omit fragments');
    }
    url.protocol = origin.protocol === 'https:' ? 'wss:' : 'ws:';
    if (token != null) url.searchParams.set('token', token);
    return url.href;
}

// onOpen runs before messages from that connection. A consumer can reset or
// buffer its state there, then reconcile the server's history and live events.
export class WsClient {
    #options;
    #socket = null;
    #timer = null;
    #running = false;
    #connected = false;
    #attempt = 0;

    constructor({
        location = globalThis.location,
        createSocket = (url) => new WebSocket(url),
        setTimer = setTimeout,
        clearTimer = clearTimeout,
        retryMin = 1000,
        retryMax = 30000,
        path,
        token,
        onOpen = () => {},
        onMessage = () => {},
        onClose = () => {},
        onError = () => {},
    } = {}) {
        if (!Number.isFinite(retryMin) || !Number.isFinite(retryMax) || retryMin <= 0 || retryMax < retryMin) {
            throw new RangeError('Invalid WebSocket retry bounds');
        }
        this.#options = {
            url: buildWebSocketURL(location, { path, token }), createSocket, setTimer, clearTimer,
            retryMin, retryMax, onOpen, onMessage, onClose, onError,
        };
    }

    start() {
        if (this.#running) return;
        this.#running = true;
        this.#connect();
    }

    stop() {
        this.#running = false;
        this.#connected = false;
        this.#attempt = 0;
        if (this.#timer !== null) this.#options.clearTimer(this.#timer);
        this.#timer = null;
        const socket = this.#socket;
        this.#socket = null;
        if (socket) {
            this.#detach(socket);
            socket.close();
        }
    }

    send(data) {
        if (this.#socket?.readyState !== 1) return false;
        this.#socket.send(data);
        return true;
    }

    #connect() {
        const { createSocket, url, onOpen, onMessage, onClose, onError } = this.#options;
        let socket;
        try {
            socket = createSocket(url);
        } catch (error) {
            this.#retry();
            onError(error);
            return;
        }
        this.#socket = socket;
        socket.onopen = () => {
            if (this.#socket !== socket) return;
            const reconnect = this.#connected;
            this.#connected = true;
            this.#attempt = 0;
            onOpen({ reconnect });
        };
        socket.onmessage = (event) => {
            if (this.#socket === socket) onMessage(event.data);
        };
        socket.onerror = (event) => {
            if (this.#socket === socket) onError(event);
        };
        socket.onclose = (event) => {
            if (this.#socket !== socket) return;
            this.#socket = null;
            this.#detach(socket);
            // The app uses 4003 to tell the caller to refresh expired credentials.
            if (event.code === 4003) this.stop();
            this.#retry();
            onClose(event);
        };
    }

    #retry() {
        if (!this.#running) return;
        const { setTimer, retryMin, retryMax } = this.#options;
        const delay = Math.min(retryMax, retryMin * 2 ** this.#attempt++);
        this.#timer = setTimer(() => {
            this.#timer = null;
            if (this.#running) this.#connect();
        }, delay);
    }

    #detach(socket) {
        socket.onopen = socket.onmessage = socket.onclose = socket.onerror = null;
    }
}
