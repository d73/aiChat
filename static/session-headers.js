// Request headers that authenticate this page's API calls with the token the server injects.
// Loaded first so every later script, classic or module, can use them.
'use strict';

window.sessionHeaders = (extra = {}) => ({ ...extra, 'X-Session-Token': window.__SESSION_TOKEN__ || '' });
window.jsonSessionHeaders = (extra = {}) => window.sessionHeaders({ 'Content-Type': 'application/json', ...extra });
