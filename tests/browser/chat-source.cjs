// Use the actual script order when extracting functions for the VM tests.
const fs = require('node:fs');
const path = require('node:path');
const root = path.join(__dirname, '../../static');
const html = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
module.exports = Array.from(html.matchAll(/src="[/]static[/](chat(?:[/][a-z-]+)?[.]js)[?]/g),
    match => fs.readFileSync(path.join(root, match[1]), 'utf8')).join('\n');
