// Renders the specs page from taski.schema.json: one section per definition in `$defs`,
// in file order. Structures (objects) get a field table, values (strings, numbers) a rule list.
// Everything shown comes from the schema; nothing about the format is written here.
// Text from the schema is escaped; backticks in descriptions become <code>.

(function () {
'use strict';

/** Where the schema is: next to this page once published, in schema/ when the repo is served as is. */
const SCHEMA_URLS = ['taski.schema.json', '../../schema/taski.schema.json'];

/** @param {unknown} s */
function esc(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
}

/** Escape, then turn `code` spans into <code>. @param {string} [s] */
function prose(s) {
  return esc(s || '').replace(/`([^`]+)`/g, '<code>$1</code>');
}

/** @param {unknown} value */
function json(value) {
  return `<code>${esc(JSON.stringify(value))}</code>`;
}

/** @param {string} ref */
function defName(ref) {
  return ref.replace(/^#\/\$defs\//, '');
}

/**
 * The type of a schema node, as HTML: a link for a $ref, `array of …` for arrays.
 * @param {any} node
 * @param {Record<string, any>} defs
 * @returns {string}
 */
function typeOf(node, defs) {
  if (node.$ref) {
    const name = defName(node.$ref);
    return `<a href="#def-${esc(name)}">${esc(defs[name]?.title || name)}</a>`;
  }
  if ('const' in node) return json(node.const);
  if (node.enum) return esc(typeof node.enum[0]);
  const types = [].concat(node.type || 'any');
  return types.map((t) => {
    if (t === 'array' && node.items) return `array of ${typeOf(node.items, defs)}`;
    if (t === 'object' && node.additionalProperties && typeof node.additionalProperties === 'object') {
      return `object of ${typeOf(node.additionalProperties, defs)}`;
    }
    return esc(t);
  }).join(' or ');
}

/**
 * Rules of a node beyond its type, as HTML list items.
 * @param {any} node
 * @param {boolean} [withExamples]
 * @returns {string[]}
 */
function rules(node, withExamples = true) {
  const out = [];
  if (node.enum) out.push(`One of ${node.enum.map(json).join(', ')}`);
  if (node.default !== undefined) out.push(`Default ${json(node.default)}`);
  if (node.minimum !== undefined && node.maximum !== undefined) out.push(`From ${node.minimum} to ${node.maximum}`);
  else if (node.minimum !== undefined) out.push(`At least ${node.minimum}`);
  else if (node.maximum !== undefined) out.push(`At most ${node.maximum}`);
  if (node.minItems) out.push(`At least ${node.minItems} item${node.minItems > 1 ? 's' : ''}`);
  if (node.uniqueItems) out.push('No duplicates');
  if (node.format) out.push(`Format <code>${esc(node.format)}</code>`);
  if (node.pattern) out.push(`Pattern <code>${esc(node.pattern)}</code>`);
  if (node.propertyNames?.pattern) out.push(`Keys match <code>${esc(node.propertyNames.pattern)}</code>`);
  if (withExamples && node.examples?.length) out.push(`Example${node.examples.length > 1 ? 's' : ''} ${node.examples.map(json).join(', ')}`);
  return out;
}

/** @param {string[]} items */
function ruleList(items) {
  return items.length ? `<ul class="spec-rules">${items.map((i) => `<li>${i}</li>`).join('')}</ul>` : '';
}

/** @param {string} [source] */
function sourceOf(source) {
  return source ? prose(source.includes('`') ? source : `\`${source}\``) : '<span class="muted">—</span>';
}

/**
 * Where a field is written: its frontmatter key and its section, each when it has one; else `x-taski-source`.
 * A section name is a `## Heading` unless it says otherwise (it already has backticks or is free text).
 * @param {any} prop
 */
function placesOf(prop) {
  const fm = prop['x-taski-frontmatter'], section = prop['x-taski-section'];
  if (!fm && !section) return sourceOf(prop['x-taski-source']);
  const out = [];
  if (fm) out.push(`<span class="spec-place">meta</span> ${fm.includes(' ') ? prose(fm) : `<code>${esc(fm)}:</code>`}`);
  if (section) out.push(`<span class="spec-place">text</span> ${/^[A-Z][^`]*$/.test(section) ? `<code>## ${esc(section)}</code>` : prose(/^[A-Z]/.test(section) ? `\`## ${section}\`` : section)}`);
  return out.join('<br>');
}

/**
 * @param {string} name
 * @param {any} def
 * @param {Record<string, any>} defs
 */
function renderDef(name, def, defs) {
  const head = `<h2>${esc(def.title || name)} <code class="spec-name">${esc(name)}</code></h2>`;
  const source = def['x-taski-source'] ? `<p class="spec-source">In Markdown: ${sourceOf(def['x-taski-source'])}</p>` : '';
  const intro = `<p>${prose(def.description)}</p>`;
  let body = '';
  if (def.type === 'object' && def.properties) {
    const required = new Set(def.required || []);
    // Required fields first, the rest in schema order.
    const fields = Object.entries(def.properties).sort(([a], [b]) => Number(required.has(b)) - Number(required.has(a)));
    // A sub-header row wherever `x-taski-group` changes.
    let group = '';
    const rows = fields.map(([field, prop]) => {
      const shown = prop.$ref && !prop.description ? { ...defs[defName(prop.$ref)], ...prop } : prop;
      const next = prop['x-taski-group'] || '';
      const header = next && next !== group ? `<tr class="spec-group"><th colspan="3" scope="colgroup">${esc(next)}</th></tr>` : '';
      group = next;
      return `${header}<tr id="def-${esc(name)}-${esc(field)}">
          <th scope="row"><code>${esc(field)}</code>${required.has(field) ? ' <span class="spec-req">required</span>' : ''}${prop['x-taski-relation'] ? ` <span class="spec-rel">relation: ${esc(prop['x-taski-relation'])}</span>` : ''}</th>
          <td><div class="spec-type-cell">${typeOf(prop, defs)}</div><div class="spec-where">${placesOf(prop)}</div></td>
          <td>${prose(shown.description)}${ruleList(rules(prop))}</td>
        </tr>`;
    }).join('');
    body = `<div class="table-wrap"><table class="support spec-table">
        <thead><tr><th>Field</th><th>Type · in Markdown</th><th>Meaning</th></tr></thead>
        <tbody>${rows}</tbody>
      </table></div>`;
    if (def.additionalProperties === false) body += '<p class="note">No other fields.</p>';
  } else {
    body = `<p class="spec-type">Type: ${typeOf(def, defs)}</p>${ruleList(rules(def, false))}`;
  }
  let example = '';
  if (def.examples?.length && def.type === 'object') {
    example = `<div class="file spec-example"><div class="bar">Example</div><pre>${esc(JSON.stringify(def.examples[0], null, 2))}</pre></div>`;
  } else if (def.examples?.length) {
    example = ruleList([`Example${def.examples.length > 1 ? 's' : ''} ${def.examples.map(json).join(', ')}`]);
  }
  return `<section class="spec" id="def-${esc(name)}">${head}${source}${intro}${body}${example}</section>`;
}

/**
 * The whole page body for a schema.
 * @param {any} schema
 * @returns {string}
 */
function renderSpec(schema) {
  const defs = schema.$defs || {};
  const names = Object.keys(defs);
  const structures = names.filter((n) => defs[n].type === 'object');
  const values = names.filter((n) => defs[n].type !== 'object');
  const toc = (/** @type {string[]} */ list) => list.map((n) => `<li><a href="#def-${esc(n)}">${esc(defs[n].title || n)}</a></li>`).join('');
  // The kinds of document: one `$ref`, or each of `anyOf`.
  const tops = (schema.$ref ? [schema.$ref] : (schema.anyOf || []).map((s) => s.$ref)).filter(Boolean).map(defName);
  const kinds = tops.map((n) => `<a href="#def-${esc(n)}">${esc(defs[n]?.title || n)}</a>`).join(' or a ');
  return `<section class="spec-overview" id="overview">
      <h2>${esc(schema.title || 'Schema')}</h2>
      <p>${prose(schema.description)}</p>
      ${kinds ? `<p class="note">Each file is a ${kinds}.</p>` : ''}
      <div class="spec-toc">
        <div><h3 class="sub">Structures</h3><ul>${toc(structures)}</ul></div>
        <div><h3 class="sub">Values</h3><ul>${toc(values)}</ul></div>
      </div>
    </section>
    ${names.map((n) => renderDef(n, defs[n], defs)).join('')}`;
}

/**
 * The right-hand menu: the overview, then every definition grouped like the contents list.
 * @param {any} schema
 * @param {string} url  Where the schema was loaded from, for the download link.
 * @returns {string}
 */
function renderNav(schema, url = 'taski.schema.json') {
  const defs = schema.$defs || {};
  const names = Object.keys(defs);
  const group = (/** @type {string} */ title, /** @type {string[]} */ list) => `<p class="spec-nav-group">${esc(title)}</p>
    <ul>${list.map((n) => `<li><a href="#def-${esc(n)}">${esc(defs[n].title || n)}</a></li>`).join('')}</ul>`;
  return `<p class="spec-nav-title">On this page</p>
    <ul><li><a href="#overview">Overview</a></li></ul>
    ${group('Structures', names.filter((n) => defs[n].type === 'object'))}
    ${group('Values', names.filter((n) => defs[n].type !== 'object'))}
    <p class="spec-nav-download"><a href="${esc(url)}" download>taski.schema.json</a></p>`;
}

/**
 * Highlight the menu entry of the section being read.
 * @param {HTMLElement} nav
 */
function followScroll(nav) {
  const links = new Map([...nav.querySelectorAll('a[href^="#"]')].map((a) => [a.getAttribute('href').slice(1), a]));
  const sections = [...links.keys()].map((id) => document.getElementById(id)).filter(Boolean);
  const visible = new Set();
  const update = () => {
    const current = sections.find((s) => visible.has(s)) || null;
    for (const [id, a] of links) a.classList.toggle('active', !!current && current.id === id);
    const active = current && links.get(current.id);
    // Keep the active entry in view when the menu is taller than the window.
    if (active && nav.scrollHeight > nav.clientHeight) {
      const top = active.offsetTop - nav.offsetTop;
      if (top < nav.scrollTop || top > nav.scrollTop + nav.clientHeight - 40) nav.scrollTop = top - nav.clientHeight / 3;
    }
  };
  const observer = new IntersectionObserver((entries) => {
    for (const e of entries) e.isIntersecting ? visible.add(e.target) : visible.delete(e.target);
    update();
  }, { rootMargin: '-80px 0px -55% 0px' });
  sections.forEach((s) => observer.observe(s));
}

async function loadSchema() {
  for (const url of SCHEMA_URLS) {
    try {
      const res = await fetch(url, { cache: 'no-cache' });
      if (res.ok) return { url, schema: await res.json() };
    } catch {
      // Not there (or opened from disk); try the next place.
    }
  }
  throw new Error('taski.schema.json was not found next to this page.');
}

async function main() {
  const out = document.getElementById('spec');
  try {
    const { url, schema } = await loadSchema();
    out.innerHTML = renderSpec(schema);
    const nav = document.getElementById('spec-nav');
    if (nav) {
      nav.innerHTML = renderNav(schema, url);
      followScroll(nav);
    }
    const id = document.getElementById('schema-id');
    if (id && schema.$id) id.textContent = schema.$id;
    for (const a of document.querySelectorAll('a[download]')) a.setAttribute('href', url);
    if (location.hash) document.getElementById(location.hash.slice(1))?.scrollIntoView();
  } catch (e) {
    out.innerHTML = `<p class="note">Could not load the schema: ${esc(/** @type {Error} */ (e).message)} Read <a href="taski.schema.json">taski.schema.json</a> directly.</p>`;
  }
}

if (typeof module !== 'undefined') module.exports = { renderSpec, renderNav };
else main();
})();
