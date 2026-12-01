// Subclasses implement onMount/onDestroy and keep resource registration here.
export class Component {
    #container = null;
    #cleanups = [];

    get container() {
        return this.#container;
    }

    mount(container) {
        if (!container || typeof container.addEventListener !== 'function') {
            throw new TypeError('Component requires a DOM container');
        }
        if (this.#container) throw new Error('Component is already mounted');
        this.#container = container;

        try {
            this.onMount(container);
        } catch (error) {
            try {
                this.destroy();
            } catch (cleanupError) {
                throw new AggregateError([error, cleanupError], 'Component mount and cleanup failed');
            }
            throw error;
        }
        return this;
    }

    destroy() {
        if (!this.#container) return;
        const errors = [];
        const container = this.#container;
        this.#container = null;

        while (this.#cleanups.length) {
            try {
                this.#cleanups.pop()();
            } catch (error) {
                errors.push(error);
            }
        }
        try {
            this.onDestroy(container);
        } catch (error) {
            errors.push(error);
        }
        if (errors.length) throw new AggregateError(errors, 'Component cleanup failed');
    }

    listen(target, type, listener, options) {
        this.#requireMount();
        const capture = typeof options === 'boolean' ? options : Boolean(options?.capture);
        target.addEventListener(type, listener, options);
        this.#cleanups.push(() => target.removeEventListener(type, listener, capture));
    }

    subscribe(store, topic, listener) {
        this.#requireMount();
        this.#cleanups.push(store.subscribe(topic, listener));
    }

    #requireMount() {
        if (!this.#container) throw new Error('Component is not mounted');
    }

    onMount(_container) {}
    onDestroy(_container) {}
}
