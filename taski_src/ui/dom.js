// Tiny DOM builder. Strings become text nodes, so content is never parsed as HTML.

(function (Taski) {
'use strict';

/**
 * @typedef {string | number | Node | null | undefined | false | Child[]} Child
 */

/**
 * @param {string} tag            Tag name with optional `.class` suffixes, e.g. `div.card.open`.
 * @param {Record<string, any> | null} [attrs]  `on*` keys add listeners; `html` sets innerHTML (trusted only).
 * @param {...Child} children
 * @returns {HTMLElement}
 */
function h(tag, attrs, ...children) {
  const [name, ...classes] = tag.split('.');
  const el = document.createElement(name || 'div');
  if (classes.length) el.className = classes.join(' ');
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k.startsWith('on') && typeof v === 'function') el.addEventListener(k.slice(2).toLowerCase(), v);
    else if (k === 'html') el.innerHTML = v;
    else if (k === 'class') el.className = [el.className, v].filter(Boolean).join(' ');
    else if (k === 'value' || k === 'checked' || k === 'disabled' || k === 'selected') /** @type {any} */ (el)[k] = v;
    else el.setAttribute(k, v === true ? '' : String(v));
  }
  append(el, children);
  return el;
}

/**
 * @param {Node} el
 * @param {Child[]} children
 */
function append(el, children) {
  for (const c of children) {
    if (c === null || c === undefined || c === false) continue;
    if (Array.isArray(c)) append(el, c);
    else el.appendChild(c instanceof Node ? c : document.createTextNode(String(c)));
  }
}

/**
 * @param {string} value
 * @param {string[]} options
 * @param {Record<string, any>} [attrs]
 */
function select(value, options, attrs = {}) {
  const all = options.includes(value) || !value ? options : [value, ...options];
  return h('select', attrs, all.map((o) => h('option', { value: o, selected: o === value }, o)));
}

const FOLD_KEY = 'taski.folded';
/** Names of the sidebars folded away ('left', 'right'), remembered in this browser. @returns {string[]} */
function foldedPanels() {
  try {
    return JSON.parse(localStorage.getItem(FOLD_KEY) || '[]');
  } catch {
    return [];
  }
}
/** Apply the remembered folds to the page. */
function applyFolds() {
  for (const name of ['left', 'right']) document.body.classList.toggle(`fold-${name}`, foldedPanels().includes(name));
}
/**
 * Fold or unfold a sidebar.
 * @param {'left' | 'right'} name
 * @returns {boolean} true when it is now folded
 */
function toggleFold(name) {
  const folded = document.body.classList.toggle(`fold-${name}`);
  try {
    localStorage.setItem(FOLD_KEY, JSON.stringify(['left', 'right'].filter((n) => document.body.classList.contains(`fold-${n}`))));
  } catch {
    // private mode: not remembered
  }
  return folded;
}

const WIDTH_KEY = 'taski.sidebar-width';
const WIDTH_DEFAULT = 240;
const WIDTH_MIN = 180;

/** The widest the sidebar may get: 600 px, and never more than 60% of the window. */
function widthMax() {
  return Math.max(WIDTH_MIN, Math.min(600, Math.round(window.innerWidth * 0.6)));
}

/**
 * Make the left sidebar resizable with the handle between it and the page: drag it, use the
 * arrow keys on it, or double-click to go back to the default. The width is remembered in
 * this browser (`localStorage`).
 * @param {HTMLElement | null} handle
 * @param {HTMLElement | null} sidebar
 */
function initSidebarResize(handle, sidebar) {
  if (!handle || !sidebar) return;
  const root = document.documentElement;
  /** @param {number} px @param {boolean} [save] */
  const apply = (px, save = false) => {
    const width = Math.min(widthMax(), Math.max(WIDTH_MIN, Math.round(px)));
    root.style.setProperty('--sidebar-width', `${width}px`);
    handle.setAttribute('aria-valuenow', String(width));
    if (save) {
      try {
        localStorage.setItem(WIDTH_KEY, String(width));
      } catch {
        // private mode: not remembered
      }
    }
    return width;
  };
  handle.setAttribute('aria-valuemin', String(WIDTH_MIN));
  handle.setAttribute('aria-valuemax', String(widthMax()));
  let saved = NaN;
  try {
    saved = Number(localStorage.getItem(WIDTH_KEY));
  } catch {
    // private mode: the default width
  }
  apply(Number.isFinite(saved) && saved > 0 ? saved : WIDTH_DEFAULT);

  handle.addEventListener('pointerdown', (e) => {
    e.preventDefault();
    handle.setPointerCapture(e.pointerId);
    document.body.classList.add('resizing');
    const left = sidebar.getBoundingClientRect().left;
    /** @param {PointerEvent} ev */
    const move = (ev) => apply(ev.clientX - left);
    const up = () => {
      handle.removeEventListener('pointermove', move);
      handle.removeEventListener('pointerup', up);
      handle.removeEventListener('pointercancel', up);
      document.body.classList.remove('resizing');
      apply(sidebar.getBoundingClientRect().width, true);
    };
    handle.addEventListener('pointermove', move);
    handle.addEventListener('pointerup', up);
    handle.addEventListener('pointercancel', up);
  });
  handle.addEventListener('keydown', (e) => {
    const now = sidebar.getBoundingClientRect().width;
    const step = e.shiftKey ? 48 : 16;
    if (e.key === 'ArrowLeft') apply(now - step, true);
    else if (e.key === 'ArrowRight') apply(now + step, true);
    else if (e.key === 'Home') apply(WIDTH_MIN, true);
    else if (e.key === 'End') apply(widthMax(), true);
    else return;
    e.preventDefault();
  });
  handle.addEventListener('dblclick', () => {
    try {
      localStorage.removeItem(WIDTH_KEY);
    } catch {
      // private mode
    }
    apply(WIDTH_DEFAULT);
  });
  // A smaller window may no longer fit the width that was saved.
  window.addEventListener('resize', () => {
    handle.setAttribute('aria-valuemax', String(widthMax()));
    apply(sidebar.getBoundingClientRect().width);
  });
}

Taski.dom = { h, select, applyFolds, toggleFold, initSidebarResize };
})(window.Taski = window.Taski || {});
