const SVG_NS = 'http://www.w3.org/2000/svg';
const LINK_PROTOCOLS = new Set(['https:', 'http:', 'mailto:', 'tel:']);
const IMAGE_PROTOCOLS = new Set(['https:', 'http:']);
const INLINE_TAGS = new Map([
    ['paragraph', 'p'], ['blockquote', 'blockquote'], ['strong', 'strong'],
    ['em', 'em'], ['del', 'del'],
]);
const COMMON_ENTITIES = new Map([
    ['&amp;', '&'], ['&lt;', '<'], ['&gt;', '>'], ['&quot;', '"'], ['&apos;', "'"],
]);

export function renderText(text, doc = document) {
    return doc.createTextNode(String(text ?? ''));
}

function decodeText(text, attribute = false) {
    let parser;
    return text.replace(/&(?:#(?:x[0-9a-f]+|\d+)|[a-z][a-z0-9]*);/gi, entity => {
        const common = COMMON_ENTITIES.get(entity);
        if (common !== undefined) return common;

        // Only pass the matched character reference to the browser parser.
        // The reference contains no quotes or angle brackets and is decoded once.
        parser ??= new DOMParser();
        if (attribute) {
            const parsed = parser.parseFromString('<i data-value="' + entity + '"></i>', 'text/html');
            return parsed.body.firstElementChild.getAttribute('data-value');
        }
        return parser.parseFromString('<body>' + entity, 'text/html').body.textContent;
    });
}

function safeUrl(value, doc, protocols) {
    const href = decodeText(value, true);
    try {
        if (protocols.has(new URL(href, doc.baseURI).protocol)) return href;
    } catch {
        // Keep the label readable when the destination could not be parsed.
    }
    return null;
}

function renderLink(token, parent, doc) {
    const href = safeUrl(token.href, doc, LINK_PROTOCOLS);
    const link = doc.createElement('a');
    if (href === null) link.dataset.blockedHref = '1';
    else link.href = href;
    if (token.title) link.dataset.hint = decodeText(token.title, true);
    appendTokens(token.tokens, link, doc);
    parent.append(link);
}

function renderTable(token, doc) {
    const table = doc.createElement('table');
    const head = table.createTHead();
    const body = table.createTBody();
    for (const [section, rows, tag] of [[head, [token.header], 'th'], [body, token.rows, 'td']]) {
        for (const cells of rows) {
            const row = section.insertRow();
            cells.forEach((cell, index) => {
                const element = doc.createElement(tag);
                if (tag === 'th') element.scope = 'col';
                if (token.align[index]) element.style.textAlign = token.align[index];
                appendTokens(cell.tokens, element, doc);
                row.append(element);
            });
        }
    }
    return table;
}

function appendTokens(tokens, parent, doc, wrapText = false) {
    for (let index = 0; index < tokens.length; index++) {
        const token = tokens[index];
        if (!wrapText || token.type !== 'text') {
            appendToken(token, parent, doc);
            continue;
        }

        const paragraph = doc.createElement('p');
        appendToken(token, paragraph, doc);
        while (tokens[index + 1]?.type === 'text') {
            paragraph.append('\n');
            appendToken(tokens[++index], paragraph, doc);
        }
        parent.append(paragraph);
    }
}

function appendToken(token, parent, doc) {
    const tag = INLINE_TAGS.get(token.type);
    if (tag) {
        const node = doc.createElement(tag);
        appendTokens(token.tokens, node, doc);
        parent.append(node);
        return;
    }

    switch (token.type) {
        case 'heading': {
            const depth = Math.max(1, Math.min(6, token.depth));
            const heading = doc.createElement('h' + depth);
            appendTokens(token.tokens, heading, doc);
            parent.append(heading);
            break;
        }
        case 'code':
        case 'codespan': {
            const code = doc.createElement('code');
            code.textContent = token.type === 'code' ? token.text.replace(/\n$/, '') + '\n' : decodeText(token.text);
            if (token.type === 'code') {
                const language = token.lang?.trim().split(/\s+/, 1)[0];
                if (language) code.className = 'language-' + language;
                const pre = doc.createElement('pre');
                pre.append(code);
                parent.append(pre);
            } else {
                parent.append(code);
            }
            break;
        }
        case 'list': {
            const list = doc.createElement(token.ordered ? 'ol' : 'ul');
            if (token.ordered && Number.isSafeInteger(token.start)) list.start = token.start;
            for (const item of token.items) {
                const li = doc.createElement('li');
                appendTokens(item.tokens, li, doc, token.loose);
                if (item.task) {
                    const checkbox = doc.createElement('input');
                    checkbox.type = 'checkbox';
                    checkbox.disabled = true;
                    checkbox.checked = item.checked;

                    if (token.loose) {
                        const first = item.tokens[0]?.type;
                        if (first !== 'text' && first !== 'paragraph') li.prepend(doc.createElement('p'));
                        li.firstElementChild.prepend(checkbox, first === 'text' ? ' \n' : ' ');
                    } else {
                        li.prepend(checkbox, ' ');
                    }
                }
                list.append(li);
            }
            parent.append(list);
            break;
        }
        case 'link':
            renderLink(token, parent, doc);
            break;
        case 'table':
            parent.append(renderTable(token, doc));
            break;
        case 'br':
        case 'hr':
            parent.append(doc.createElement(token.type));
            break;
        case 'text':
            if (token.tokens) appendTokens(token.tokens, parent, doc);
            else parent.append(renderText(decodeText(token.text), doc));
            break;
        case 'escape':
            parent.append(renderText(decodeText(token.text), doc));
            break;
        case 'image': {
            const alt = decodeText(token.text, true);
            const src = safeUrl(token.href, doc, IMAGE_PROTOCOLS);
            if (src === null) {
                parent.append(renderText(alt, doc));
            } else {
                const image = doc.createElement('img');
                image.alt = alt;
                if (token.title) image.dataset.hint = decodeText(token.title, true);
                image.src = src;
                parent.append(image);
            }
            break;
        }
        case 'space':
            break;
        default:
            // Raw markup and unknown extensions stay literal.
            parent.append(renderText(token.raw, doc));
    }
}

// Use the existing Marked lexer when available. Construct the DOM from tokens,
// including when Markdown contains HTML, and fall back to a text node without it.
export function renderMarkdown(markdown, { lexer = globalThis.marked?.lexer, doc = document } = {}) {
    const text = String(markdown ?? '');
    const fragment = doc.createDocumentFragment();
    if (lexer) appendTokens(lexer(text, { gfm: true, breaks: true }), fragment, doc);
    else fragment.append(renderText(text, doc));
    return fragment;
}

// Path data comes from app icons. CSS/the UI kit can consume data-tooltip.
export function createIcon(pathData, { label, tooltip = label, doc = document } = {}) {
    const icon = doc.createElementNS(SVG_NS, 'svg');
    icon.setAttribute('viewBox', '0 0 24 24');
    icon.setAttribute('fill', 'none');
    icon.setAttribute('stroke', 'currentColor');
    icon.setAttribute('focusable', 'false');
    if (label) {
        icon.setAttribute('role', 'img');
        icon.setAttribute('aria-label', label);
        icon.dataset.tooltip = tooltip;
    } else {
        icon.setAttribute('aria-hidden', 'true');
    }
    const path = doc.createElementNS(SVG_NS, 'path');
    path.setAttribute('d', pathData);
    icon.append(path);
    return icon;
}
