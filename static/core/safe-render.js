const SVG_NS = 'http://www.w3.org/2000/svg';
const LINK_PROTOCOLS = new Set(['https:', 'http:', 'mailto:', 'tel:']);
const IMAGE_PROTOCOLS = new Set(['https:', 'http:']);
const INLINE_TAGS = new Map([
    ['paragraph', 'p'], ['blockquote', 'blockquote'], ['strong', 'strong'],
    ['em', 'em'], ['del', 'del'],
]);
const ENTITIES = new Map([
    ['amp', '&'], ['lt', '<'], ['gt', '>'], ['quot', '"'], ['apos', "'"],
]);

export function renderText(text, doc = document) {
    return doc.createTextNode(String(text ?? ''));
}

function decodeText(text) {
    return text.replace(/&(?:#(x[0-9a-f]+|[0-9]+)|(amp|lt|gt|quot|apos));/gi, (entity, number, name) => {
        if (name) return ENTITIES.get(name.toLowerCase());
        const hex = number[0].toLowerCase() === 'x';
        const point = Number.parseInt(hex ? number.slice(1) : number, hex ? 16 : 10);
        return point === 0 || point > 0x10ffff || (point >= 0xd800 && point <= 0xdfff)
            ? '\ufffd'
            : String.fromCodePoint(point);
    });
}

function safeUrl(value, doc, protocols) {
    const href = decodeText(value);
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
    if (token.title) link.title = decodeText(token.title);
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

function appendTokens(tokens, parent, doc) {
    for (const token of tokens) appendToken(token, parent, doc);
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
                if (item.task) {
                    const checkbox = doc.createElement('input');
                    checkbox.type = 'checkbox';
                    checkbox.disabled = true;
                    checkbox.checked = item.checked;
                    li.append(checkbox, ' ');
                }
                appendTokens(item.tokens, li, doc);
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
            const alt = decodeText(token.text);
            const src = safeUrl(token.href, doc, IMAGE_PROTOCOLS);
            if (src === null) {
                parent.append(renderText(alt, doc));
            } else {
                const image = doc.createElement('img');
                image.alt = alt;
                if (token.title) image.title = decodeText(token.title);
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
