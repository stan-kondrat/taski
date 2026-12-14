// Markdown helpers: a strict frontmatter subset, section/link extraction,
// checklist toggling and a small HTML renderer. Every edit function takes the
// full file text and returns new text, touching only the lines it must.

(function (Taski) {
'use strict';

/**
 * @typedef {Object} Frontmatter
 * @property {Map<string, string>} fields  Keys in file order.
 * @property {string} body                 Text after the closing `---`.
 * @property {boolean} present             Whether the file had a frontmatter block.
 */

/** @param {string} text */
function eolOf(text) {
  return text.includes('\r\n') ? '\r\n' : '\n';
}

/** @param {string} text */
function splitLines(text) {
  return text.split(/\r?\n/);
}

/**
 * Locate the frontmatter block. Returns the index of the closing `---` line,
 * or -1 when the file has no frontmatter.
 * @param {string[]} lines
 */
function frontmatterEnd(lines) {
  if (lines[0] !== '---') return -1;
  for (let i = 1; i < lines.length; i++) {
    if (lines[i] === '---') return i;
  }
  return -1;
}

const FIELD_RE = /^([A-Za-z][\w-]*):\s?(.*)$/;

/**
 * @param {string} text
 * @returns {Frontmatter}
 */
function parseFrontmatter(text) {
  const lines = splitLines(text);
  const end = frontmatterEnd(lines);
  const fields = new Map();
  if (end < 0) return { fields, body: text, present: false };
  for (let i = 1; i < end; i++) {
    const m = FIELD_RE.exec(lines[i]);
    if (m && !fields.has(m[1])) fields.set(m[1], m[2].trim());
  }
  return { fields, body: lines.slice(end + 1).join(eolOf(text)), present: true };
}

/**
 * Set (or with `null`, remove) one frontmatter field, keeping every other line.
 * @param {string} text
 * @param {string} key
 * @param {string | null} value
 */
function setField(text, key, value) {
  const eol = eolOf(text);
  const lines = splitLines(text);
  let end = frontmatterEnd(lines);
  if (end < 0) {
    if (value === null) return text;
    return ['---', `${key}: ${value}`, '---', ...lines].join(eol);
  }
  for (let i = 1; i < end; i++) {
    const m = FIELD_RE.exec(lines[i]);
    if (m && m[1] === key) {
      if (value === null) lines.splice(i, 1);
      else lines[i] = `${key}: ${value}`;
      return lines.join(eol);
    }
  }
  if (value !== null) lines.splice(end, 0, `${key}: ${value}`);
  return lines.join(eol);
}

/**
 * Title from the first level-one heading of the body.
 * @param {string} body
 */
function getTitle(body) {
  for (const line of splitLines(body)) {
    const m = /^#\s+(.+?)\s*#*\s*$/.exec(line);
    if (m) return m[1];
  }
  return '';
}

/**
 * Lines outside fenced code blocks, with their index in `lines`.
 * @param {string[]} lines
 * @returns {number[]}
 */
function proseLineIndexes(lines) {
  const out = [];
  let fence = '';
  for (let i = 0; i < lines.length; i++) {
    const m = /^\s*(`{3,}|~{3,})/.exec(lines[i]);
    if (m) {
      if (!fence) fence = m[1][0];
      else if (m[1][0] === fence) fence = '';
      continue;
    }
    if (!fence) out.push(i);
  }
  return out;
}

/**
 * Range of a `## heading` section: [first content line, end exclusive), or null.
 * @param {string[]} lines
 * @param {string} heading
 */
function sectionRange(lines, heading) {
  const want = heading.trim().toLowerCase();
  const prose = proseLineIndexes(lines);
  let start = -1;
  for (const i of prose) {
    const m = /^(#{1,6})\s+(.+?)\s*$/.exec(lines[i]);
    if (!m) continue;
    if (start >= 0 && m[1].length <= 2) return [start, i];
    if (start < 0 && m[1].length === 2 && m[2].toLowerCase() === want) start = i + 1;
  }
  return start >= 0 ? [start, lines.length] : null;
}

/**
 * @typedef {Object} Link
 * @property {string} text
 * @property {string} href
 */

/**
 * Markdown links inside a `## heading` section.
 * @param {string} text
 * @param {string} heading
 * @returns {Link[]}
 */
function sectionLinks(text, heading) {
  const lines = splitLines(text);
  const range = sectionRange(lines, heading);
  if (!range) return [];
  const links = [];
  const re = /\[([^\]]*)\]\(([^)\s]+)(?:\s+"[^"]*")?\)/g;
  for (let i = range[0]; i < range[1]; i++) {
    for (const m of lines[i].matchAll(re)) links.push({ text: m[1], href: m[2] });
  }
  return links;
}

/**
 * Text of the top-level list items (`- item`, `* item`) inside a `## heading` section.
 * @param {string} text
 * @param {string} heading
 * @returns {string[]}
 */
function sectionItems(text, heading) {
  const lines = splitLines(text);
  const range = sectionRange(lines, heading);
  if (!range) return [];
  const items = [];
  for (let i = range[0]; i < range[1]; i++) {
    const m = /^[-*+]\s+(.+?)\s*$/.exec(lines[i]);
    if (m) items.push(m[1]);
  }
  return items;
}

/**
 * Append a line to the end of a `## heading` section, creating the section
 * at the end of the file if needed.
 * @param {string} text
 * @param {string} heading
 * @param {string} line
 */
function appendToSection(text, heading, line) {
  const eol = eolOf(text);
  const lines = splitLines(text);
  const range = sectionRange(lines, heading);
  if (!range) {
    while (lines.length && lines[lines.length - 1] === '') lines.pop();
    lines.push('', `## ${heading}`, '', line, '');
    return lines.join(eol);
  }
  let at = range[1];
  while (at > range[0] && lines[at - 1].trim() === '') at--;
  if (at === range[0]) {
    lines.splice(at, 0, '', line);
    // keep a blank line before the next heading
    if (at + 2 < lines.length && lines[at + 2].trim() !== '') lines.splice(at + 2, 0, '');
  } else {
    lines.splice(at, 0, line);
  }
  return lines.join(eol);
}

/**
 * Remove the top-level list items of a `## heading` section that `drop` picks (by their text).
 * @param {string} text
 * @param {string} heading
 * @param {(item: string) => boolean} drop
 */
function removeSectionItems(text, heading, drop) {
  const lines = splitLines(text);
  const range = sectionRange(lines, heading);
  if (!range) return text;
  for (let i = range[1] - 1; i >= range[0]; i--) {
    const m = /^[-*+]\s+(.+?)\s*$/.exec(lines[i]);
    if (m && drop(m[1])) lines.splice(i, 1);
  }
  return lines.join(eolOf(text));
}

/**
 * Replace the top-level list items of a `## heading` section with `items` (each written `- item`),
 * where the first item was; other lines of the section stay. With no items left and nothing else in
 * the section, the section goes. A section that does not exist is created at the end (unless `items` is empty).
 * @param {string} text
 * @param {string} heading
 * @param {string[]} items
 */
function setSectionItems(text, heading, items) {
  const eol = eolOf(text);
  const lines = splitLines(text);
  const written = items.map((i) => `- ${i}`);
  const range = sectionRange(lines, heading);
  if (!range) {
    if (!items.length) return text;
    while (lines.length && lines[lines.length - 1] === '') lines.pop();
    lines.push('', `## ${heading}`, '', ...written, '');
    return lines.join(eol);
  }
  const [start, stop] = range;
  const isItem = (/** @type {string} */ l) => /^[-*+]\s+/.test(l);
  const inside = lines.slice(start, stop);
  const kept = inside.filter((l) => !isItem(l));
  if (!items.length && kept.every((l) => l.trim() === '')) {
    lines.splice(start - 1, stop - start + 1);
    return lines.join(eol);
  }
  const first = inside.findIndex(isItem);
  /** @type {string[]} */
  let body;
  if (first >= 0) {
    body = [...kept.slice(0, first), ...written, ...kept.slice(first)];
  } else {
    let at = kept.length;
    while (at > 0 && kept[at - 1].trim() === '') at--;
    body = [...kept.slice(0, at), '', ...written, ...kept.slice(at)];
  }
  const after = body.indexOf(written[written.length - 1]) + 1;
  if (written.length && after < body.length && body[after].trim() !== '') body.splice(after, 0, '');
  if (written.length && after >= body.length && stop < lines.length) body.push('');
  lines.splice(start, stop - start, ...body);
  return lines.join(eol);
}

/**
 * Range of a `### sub` heading inside a `## heading` section: [first content line, end exclusive), or null.
 * @param {string[]} lines
 * @param {string} heading
 * @param {string} sub
 */
function subsectionRange(lines, heading, sub) {
  const range = sectionRange(lines, heading);
  if (!range) return null;
  const want = sub.trim().toLowerCase();
  let start = -1;
  for (let i = range[0]; i < range[1]; i++) {
    const m = /^(#{1,6})\s+(.+?)\s*$/.exec(lines[i]);
    if (!m) continue;
    if (start >= 0) return [start, i];
    if (m[1].length === 3 && m[2].toLowerCase() === want) start = i + 1;
  }
  return start >= 0 ? [start, range[1]] : null;
}

/**
 * The value under `### sub` in a `## heading` section: its first non-empty line, or undefined.
 * @param {string} text
 * @param {string} heading
 * @param {string} sub
 */
function subsectionValue(text, heading, sub) {
  const lines = splitLines(text);
  const range = subsectionRange(lines, heading, sub);
  if (!range) return undefined;
  for (let i = range[0]; i < range[1]; i++) if (lines[i].trim()) return lines[i].trim();
  return undefined;
}

/**
 * Set the value under `### sub` in a `## heading` section (its first non-empty line), or with `null`
 * remove the subsection. Returns null when there is no such subsection, so the caller can write elsewhere.
 * @param {string} text
 * @param {string} heading
 * @param {string} sub
 * @param {string | null} value
 */
function setSubsectionValue(text, heading, sub, value) {
  const lines = splitLines(text);
  const range = subsectionRange(lines, heading, sub);
  if (!range) return null;
  if (value === null) {
    lines.splice(range[0] - 1, range[1] - range[0] + 1);
    return lines.join(eolOf(text));
  }
  for (let i = range[0]; i < range[1]; i++) {
    if (lines[i].trim()) {
      lines[i] = value;
      return lines.join(eolOf(text));
    }
  }
  lines.splice(range[0], 0, '', value);
  return lines.join(eolOf(text));
}

/**
 * Text without a `## heading` section, for display only. Sections holding
 * checkboxes are kept so checkbox numbering still matches `setCheckbox`.
 * @param {string} text
 * @param {string} heading
 */
function withoutSection(text, heading) {
  const lines = splitLines(text);
  const range = sectionRange(lines, heading);
  if (!range) return text;
  const inside = lines.slice(range[0], range[1]);
  if (inside.some((l) => CHECKBOX_RE.test(l))) return text;
  lines.splice(range[0] - 1, range[1] - range[0] + 1);
  return lines.join(eolOf(text));
}

const CHECKBOX_RE = /^(\s*[-*+]\s+\[)([ xX/?-])(\]\s)/;

/** The state of each checklist mark, and the mark each state is written with. */
const CHECK_STATES = { ' ': 'open', '/': 'doing', x: 'done', X: 'done', '-': 'cancelled', '?': 'question' };
const CHECK_MARKS = { open: ' ', doing: '/', done: 'x', cancelled: '-', question: '?' };

/**
 * @typedef {'open' | 'doing' | 'done' | 'cancelled' | 'question'} CheckState
 */

/**
 * @typedef {Object} ChecklistItem
 * @property {number} index
 * @property {CheckState} state  `- [ ]` open, `- [/]` doing, `- [x]` done, `- [-]` cancelled, `- [?]` question.
 * @property {boolean} done      state is `done`.
 * @property {string} text
 */

/**
 * Checkboxes in document order, outside code blocks.
 * @param {string} text
 * @returns {ChecklistItem[]}
 */
function checklist(text) {
  const lines = splitLines(text);
  const items = [];
  for (const i of proseLineIndexes(lines)) {
    const m = CHECKBOX_RE.exec(lines[i]);
    if (m) {
      const state = /** @type {CheckState} */ (CHECK_STATES[/** @type {keyof typeof CHECK_STATES} */ (m[2])]);
      items.push({ index: items.length, state, done: state === 'done', text: lines[i].slice(m[0].length) });
    }
  }
  return items;
}

/**
 * Checklist progress: done items of the ones that count. Cancelled items do not count.
 * @param {ChecklistItem[]} items
 */
function checklistProgress(items) {
  const counted = items.filter((i) => i.state !== 'cancelled');
  return { done: counted.filter((i) => i.done).length, total: counted.length };
}

/**
 * Set the n-th checkbox (same order as `checklist`): `true` done, `false` open, or a state.
 * @param {string} text
 * @param {number} n
 * @param {boolean | CheckState} done
 */
function setCheckbox(text, n, done) {
  const mark = typeof done === 'string' ? CHECK_MARKS[done] ?? ' ' : done ? 'x' : ' ';
  const lines = splitLines(text);
  let count = 0;
  for (const i of proseLineIndexes(lines)) {
    if (!CHECKBOX_RE.test(lines[i])) continue;
    if (count++ === n) {
      lines[i] = lines[i].replace(CHECKBOX_RE, `$1${mark}$3`);
      return lines.join(eolOf(text));
    }
  }
  return text;
}

/** @param {string} s */
function escapeHtml(s) {
  return s.replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c] || c);
}

/**
 * @typedef {Object} RenderOptions
 * @property {(href: string) => string} [resolveLink]  Maps a link target to the href to use.
 */

/** @param {string} href */
function safeHref(href) {
  if (/^(https?:|mailto:|#|\.{0,2}\/|[\w.-]+(\/|$|#|\?))/i.test(href) && !/^\s*javascript:/i.test(href)) return href;
  return '#';
}

/**
 * @param {string} s
 * @param {RenderOptions} opts
 */
function renderInline(s, opts) {
  const codes = [];
  let out = escapeHtml(s).replace(/`([^`]+)`/g, (_, c) => {
    codes.push(c);
    return `\u0000${codes.length - 1}\u0000`;
  });
  out = out
    .replace(/\[([^\]]*)\]\(([^)\s]+)\)/g, (_, label, href) => {
      const raw = href.replace(/&amp;/g, '&');
      const target = opts.resolveLink ? opts.resolveLink(raw) : raw;
      const external = /^https?:/i.test(target);
      return `<a href="${escapeHtml(safeHref(target))}"${external ? ' target="_blank" rel="noopener noreferrer"' : ''}>${label}</a>`;
    })
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
    .replace(/(^|[^*])\*([^*]+)\*/g, '$1<em>$2</em>')
    .replace(/~~([^~]+)~~/g, '<del>$1</del>');
  return out.replace(/\u0000(\d+)\u0000/g, (_, i) => `<code>${codes[Number(i)]}</code>`);
}

/**
 * Render a Markdown body to HTML. Checkboxes get `data-check="<n>"` matching
 * `setCheckbox` numbering when the same text is passed to both.
 * @param {string} body
 * @param {RenderOptions} [opts]
 */
function renderMarkdown(body, opts = {}) {
  const lines = splitLines(body);
  const html = [];
  let para = [];
  /** @type {string[]} */
  let listStack = [];
  let checkN = 0;
  let i = 0;

  const flushPara = () => {
    if (para.length) html.push(`<p>${renderInline(para.join(' '), opts)}</p>`);
    para = [];
  };
  const closeLists = () => {
    while (listStack.length) html.push(`</${listStack.pop()}>`);
  };

  while (i < lines.length) {
    const line = lines[i];
    const fence = /^\s*(`{3,}|~{3,})\s*([\w-]*)/.exec(line);
    if (fence) {
      flushPara();
      closeLists();
      const code = [];
      i++;
      while (i < lines.length && !lines[i].trim().startsWith(fence[1])) code.push(lines[i++]);
      i++;
      html.push(`<pre><code>${escapeHtml(code.join('\n'))}</code></pre>`);
      continue;
    }
    const heading = /^(#{1,6})\s+(.+?)\s*#*\s*$/.exec(line);
    if (heading) {
      flushPara();
      closeLists();
      const n = heading[1].length;
      html.push(`<h${n}>${renderInline(heading[2], opts)}</h${n}>`);
      i++;
      continue;
    }
    const item = /^(\s*)([-*+]|\d+[.)])\s+(.*)$/.exec(line);
    if (item) {
      flushPara();
      const tag = /\d/.test(item[2]) ? 'ol' : 'ul';
      const depth = Math.floor(item[1].replace(/\t/g, '  ').length / 2) + 1;
      while (listStack.length > depth) html.push(`</${listStack.pop()}>`);
      if (listStack.length === depth && listStack[depth - 1] !== tag) html.push(`</${listStack.pop()}>`);
      while (listStack.length < depth) {
        listStack.push(tag);
        html.push(`<${tag}>`);
      }
      const check = /^\[([ xX/?-])\]\s+(.*)$/.exec(item[3]);
      if (check && tag === 'ul') {
        const state = CHECK_STATES[/** @type {keyof typeof CHECK_STATES} */ (check[1])];
        const badge = state === 'doing' || state === 'question' ? ` <span class="check-state">${state}</span>` : '';
        html.push(`<li class="check ${state}"><label><input type="checkbox" data-check="${checkN++}"${state === 'done' ? ' checked' : ''}> <span>${renderInline(check[2], opts)}</span>${badge}</label></li>`);
      } else {
        html.push(`<li>${renderInline(item[3], opts)}</li>`);
      }
      i++;
      continue;
    }
    if (/^\s*>/.test(line)) {
      flushPara();
      closeLists();
      const quote = [];
      while (i < lines.length && /^\s*>/.test(lines[i])) quote.push(lines[i++].replace(/^\s*>\s?/, ''));
      html.push(`<blockquote>${renderInline(quote.join(' '), opts)}</blockquote>`);
      continue;
    }
    if (/^\s*\|/.test(line) && i + 1 < lines.length && /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/.test(lines[i + 1])) {
      flushPara();
      closeLists();
      const cells = (/** @type {string} */ row) => row.trim().replace(/^\||\|$/g, '').split('|').map((c) => c.trim());
      const align = cells(lines[i + 1]).map((c) => (c.endsWith(':') ? (c.startsWith(':') ? 'center' : 'right') : ''));
      const cell = (/** @type {string} */ tag, /** @type {string} */ c, /** @type {number} */ n) =>
        `<${tag}${align[n] ? ` style="text-align:${align[n]}"` : ''}>${renderInline(c, opts)}</${tag}>`;
      const rows = [`<thead><tr>${cells(line).map((c, n) => cell('th', c, n)).join('')}</tr></thead>`, '<tbody>'];
      i += 2;
      while (i < lines.length && /^\s*\|/.test(lines[i])) rows.push(`<tr>${cells(lines[i++]).map((c, n) => cell('td', c, n)).join('')}</tr>`);
      html.push(`<table>${rows.join('')}</tbody></table>`);
      continue;
    }
    if (/^\s*([-*_])(\s*\1){2,}\s*$/.test(line)) {
      flushPara();
      closeLists();
      html.push('<hr>');
      i++;
      continue;
    }
    if (line.trim() === '') {
      flushPara();
      closeLists();
      i++;
      continue;
    }
    if (listStack.length) closeLists();
    para.push(line.trim());
    i++;
  }
  flushPara();
  closeLists();
  return html.join('\n');
}

/**
 * Lowercase, dash-separated name usable as a file or folder name.
 * @param {string} title
 */
function slugify(title) {
  return title
    .toLowerCase()
    .normalize('NFKD')
    .replace(/[̀-ͯ]/g, '')
    .replace(/[^\p{L}\p{N}]+/gu, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 60) || 'untitled';
}

Taski.markdown = {
  parseFrontmatter, setField, getTitle, sectionLinks, sectionItems, appendToSection, removeSectionItems, setSectionItems, subsectionValue, setSubsectionValue,
  withoutSection, checklist, checklistProgress, setCheckbox, CHECK_STATES, CHECK_MARKS, escapeHtml, renderMarkdown, slugify,
};
})(window.Taski = window.Taski || {});
