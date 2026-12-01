import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { createServer } from 'node:http';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';

const browser = process.argv[2];
const tempRoot = process.argv[3];
if (!browser || !tempRoot) {
    throw new Error('Usage: node tests/frontend_foundation_browser.mjs <Chromium executable> <scratch directory>');
}

const repository = new URL('../', import.meta.url);
const assets = new Map([
    ['/tests/fixtures/marked-12.0.2.min.js', 'text/javascript'],
    ['/tests/browser/frontend_foundation.js', 'text/javascript'],
    ['/static/core/component.js', 'text/javascript'],
    ['/static/core/safe-render.js', 'text/javascript'],
    ['/static/core/store.js', 'text/javascript'],
    ['/static/tokens.css', 'text/css'],
]);
const harness = '<!doctype html><meta charset="utf-8"><link rel="stylesheet" href="/static/tokens.css">' +
    '<script src="/tests/fixtures/marked-12.0.2.min.js"></script>' +
    '<script type="module" src="/tests/browser/frontend_foundation.js"></script>' +
    '<pre id="result">PENDING</pre>';

const server = createServer(async (request, response) => {
    const path = request.url;
    if (path === '/') {
        response.writeHead(200, { 'Content-Type': 'text/html' }).end(harness);
    } else if (assets.has(path)) {
        try {
            const body = await readFile(fileURLToPath(new URL(path.slice(1), repository)));
            response.writeHead(200, { 'Content-Type': assets.get(path) }).end(body);
        } catch {
            response.writeHead(500).end();
        }
    } else {
        response.writeHead(404).end();
    }
});

const profile = await mkdtemp(join(tempRoot, 'job104-headless-'));
try {
    await new Promise((resolve, reject) => {
        server.once('error', reject);
        server.listen(0, '127.0.0.1', resolve);
    });
    const { stdout } = await promisify(execFile)(browser, [
        '--headless', '--disable-gpu', '--disable-background-networking', '--no-first-run',
        '--user-data-dir=' + profile, '--dump-dom', 'http://127.0.0.1:' + server.address().port,
    ], { windowsHide: true, timeout: 30000 });
    const result = stdout.match(/<pre id="result">([^<]*)<\/pre>/)?.[1];
    assert.match(result ?? stdout, /^PASS \d+ headless checks$/);
    console.log(result);
} finally {
    server.close();
    await rm(profile, { recursive: true, force: true, maxRetries: 10 });
}
