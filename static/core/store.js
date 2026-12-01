const collectionKeys = {
    channels: (channel) => typeof channel === 'string' ? channel : channel.name,
    messages: (message) => message.id,
    jobs: (job) => job.id,
    presence: (agent) => agent.identity ?? agent.name,
};

function recordKey(value) {
    if (typeof value === 'string' && value.length) return value;
    if (typeof value === 'number' && Number.isFinite(value)) return String(value);
    throw new TypeError('Store records require a nonempty string or a finite numeric key');
}

export function compareMessageIds(left, right) {
    return Number(left.id) - Number(right.id);
}

// Snapshot order follows insertion order unless the caller supplies a comparator.
export class AppStore {
    #collections = new Map();
    #listeners = new Map();

    constructor({ keys = {} } = {}) {
        for (const [topic, getKey] of Object.entries(collectionKeys)) {
            this.#collections.set(topic, { getKey: keys[topic] ?? getKey, records: new Map() });
        }
    }

    snapshot(topic, compare) {
        const records = Array.from(this.#collection(topic).records.values());
        return compare ? records.sort(compare) : records;
    }

    subscribe(topic, listener) {
        this.#collection(topic);
        if (typeof listener !== 'function') throw new TypeError('Store listener must be a function');
        const listeners = this.#listeners.get(topic) ?? new Set();
        this.#listeners.set(topic, listeners);
        const subscription = { listener };
        listeners.add(subscription);
        return () => listeners.delete(subscription);
    }

    emit(topic) {
        const records = this.snapshot(topic);
        for (const { listener } of Array.from(this.#listeners.get(topic) ?? [])) {
            listener(records);
        }
    }

    // Use replace for an authoritative snapshot and upsert for replayed/live records.
    // When the same key occurs twice, the last record wins.
    replace(topic, records) {
        this.#write(topic, records, new Map());
    }

    upsert(topic, records) {
        this.#write(topic, records, this.#collection(topic).records);
    }

    remove(topic, key) {
        if (this.#collection(topic).records.delete(recordKey(key))) this.emit(topic);
    }

    #write(topic, records, next) {
        const collection = this.#collection(topic);
        const entries = Array.from(records, (record) => [recordKey(collection.getKey(record)), record]);
        for (const [key, record] of entries) next.set(key, record);
        collection.records = next;
        this.emit(topic);
    }

    #collection(topic) {
        const collection = this.#collections.get(topic);
        if (!collection) throw new RangeError(`Unknown store topic: ${topic}`);
        return collection;
    }
}
