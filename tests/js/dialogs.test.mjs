// Unit tests of the dialogs of the shell (static/js/main.js) and the keyboard: the focus goes
// into a dialog when it opens and back to what opened it on close, Tab stays inside it, and a
// dialog whose fields changed is not closed by Escape or a click on its backdrop (Cancel still
// closes it). Run by `make js-test`.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const SOURCE = readFileSync(new URL('../../static/js/main.js', import.meta.url), 'utf8');

// A focusable element: `matches` lists the selectors of main.js it answers to.
function element(name, { matches = [], parent = null } = {}) {
  const el = {
    name,
    attrs: new Map(),
    matches,
    parent,
    getAttribute: (key) => (el.attrs.has(key) ? el.attrs.get(key) : null),
    setAttribute: (key, value) => el.attrs.set(key, value),
    hasAttribute: (key) => el.attrs.has(key),
    closest: (selector) => {
      for (let node = el; node; node = node.parent) {
        if (node.matches.some((m) => selector.includes(m))) return node;
      }
      return null;
    },
    focus: () => { el.page.document.activeElement = el; },
  };
  return el;
}

// A dialog of #modal-container holding `children`, each answering to selectors by keyword.
function dialog(page, id, children) {
  const modal = element(id, { matches: ['.ns-modal'] });
  modal.id = id;
  modal.page = page;
  modal.children = children;
  children.forEach((child) => { child.parent = modal; child.page = page; });
  modal.querySelectorAll = (selector) =>
    children.filter((child) => child.matches.some((m) => selector.includes(m)));
  modal.remove = () => { page.modals = page.modals.filter((m) => m !== modal); };
  return modal;
}

function shell() {
  const listeners = {};
  const page = { modals: [], attached: new Set() };
  const container = {
    id: 'modal-container',
    querySelectorAll: (selector) => (selector === '.ns-modal' ? page.modals.slice() : []),
    querySelector: (selector) => (selector === '.ns-modal' ? page.modals[0] || null : null),
  };
  const body = {
    classList: { add() {}, remove() {}, contains: () => false },
    contains: (el) => page.attached.has(el),
  };
  const document = {
    activeElement: body,
    body,
    documentElement: { getAttribute: () => 'light', setAttribute() {} },
    getElementById: (id) => (id === 'modal-container' ? container : null),
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener(name, fn) { (listeners[name] = listeners[name] || []).push(fn); },
  };
  page.document = document;
  const window = {
    matchMedia: () => ({ matches: false }),
    addEventListener() {},
    location: { href: 'http://testserver/', origin: 'http://testserver' },
  };
  vm.runInNewContext(SOURCE, {
    window,
    document,
    localStorage: { getItem: () => null, setItem() {} },
    setTimeout: () => 0,
    CustomEvent: function CustomEvent() {},
    URL,
  });
  const fire = (name, event) => (listeners[name] || []).forEach((fn) => fn(event));
  const key = (name, shiftKey = false) => {
    const event = { key: name, shiftKey, prevented: false, preventDefault() { event.prevented = true; } };
    fire('keydown', event);
    return event;
  };
  const click = (target) => fire('click', { target, preventDefault() {} });
  // htmx asks for a dialog from `trigger`, then swaps it into #modal-container.
  const open = (trigger, modal) => {
    fire('htmx:beforeRequest', { detail: { target: container, elt: trigger } });
    page.modals.push(modal);
    fire('htmx:afterSwap', { detail: { target: container, xhr: { status: 200 } } });
  };
  return { page, window, document, fire, key, click, open };
}

function stopDialog(page) {
  const radio = element('radio', { matches: ['input:not', 'FIELD'] });
  const cancel = element('cancel', { matches: ['button:not', '[data-close]'] });
  const submit = element('submit', { matches: ['button:not'] });
  return { modal: dialog(page, 'm-stop', [radio, cancel, submit]), radio, cancel, submit };
}

test('a dialog takes the focus on its first field, and gives it back on close', () => {
  const page = shell();
  const trigger = element('stop-button', { matches: [] });
  trigger.page = page.page;
  page.page.attached.add(trigger);
  page.document.activeElement = trigger;
  const { modal, radio } = stopDialog(page.page);
  page.open(trigger, modal);
  assert.equal(page.document.activeElement, radio);
  page.key('Escape');
  assert.equal(page.page.modals.length, 0);
  assert.equal(page.document.activeElement, trigger);
});

test('a dialog with no field focuses its first button', () => {
  const page = shell();
  const cancel = element('cancel', { matches: ['button:not', '[data-close]'] });
  const ok = element('ok', { matches: ['button:not'] });
  const modal = dialog(page.page, 'm-confirm', [cancel, ok]);
  page.open(null, modal);
  assert.equal(page.document.activeElement, cancel);
});

test('a form sent back with errors focuses the invalid field and stays guarded', () => {
  const { initialTarget } = shell().window.NetStudio.dialogs;
  const page = shell();
  const name = element('name', { matches: ['input:not', 'FIELD'] });
  const port = element('port', { matches: ['input:not', 'input.is-invalid'] });
  const modal = dialog(page.page, 'm-forward', [name, port]);
  assert.equal(initialTarget(modal), port);
  page.page.modals.push(modal);
  page.fire('htmx:afterSwap', { detail: { target: { id: 'modal-container', querySelector: () => modal }, xhr: { status: 422 } } });
  assert.ok(modal.hasAttribute('data-dirty'));
});

test('Tab and Shift+Tab stay inside the dialog', () => {
  const page = shell();
  const { modal, radio, submit } = stopDialog(page.page);
  page.open(null, modal);
  page.document.activeElement = submit;
  let event = page.key('Tab');
  assert.ok(event.prevented);
  assert.equal(page.document.activeElement, radio);
  event = page.key('Tab', true);
  assert.ok(event.prevented);
  assert.equal(page.document.activeElement, submit);
  page.document.activeElement = radio;
  event = page.key('Tab');
  assert.equal(event.prevented, false, 'inside the dialog the browser moves the focus');
});

test('the cycle goes back to the first or the last element', () => {
  const { nextInCycle } = shell().window.NetStudio.dialogs;
  const items = ['a', 'b', 'c'];
  assert.equal(nextInCycle(items, 'c', false), 'a');
  assert.equal(nextInCycle(items, 'a', true), 'c');
  assert.equal(nextInCycle(items, 'b', false), null);
  assert.equal(nextInCycle(items, 'outside', false), 'a');
  assert.equal(nextInCycle(items, 'outside', true), 'c');
  assert.equal(nextInCycle([], 'a', false), null);
});

test('a changed dialog ignores Escape and its backdrop; Cancel closes it', () => {
  const page = shell();
  const { modal, radio, cancel } = stopDialog(page.page);
  page.open(null, modal);
  page.fire('change', { target: radio });
  assert.ok(modal.hasAttribute('data-dirty'));
  page.key('Escape');
  page.click(modal);
  assert.equal(page.page.modals.length, 1, 'still open');
  page.click(cancel);
  assert.equal(page.page.modals.length, 0);
});

test('an unchanged dialog closes on Escape or a click on its backdrop', () => {
  const page = shell();
  const first = stopDialog(page.page);
  page.open(null, first.modal);
  page.click(first.modal);
  assert.equal(page.page.modals.length, 0);
  const second = stopDialog(page.page);
  page.open(null, second.modal);
  page.key('Escape');
  assert.equal(page.page.modals.length, 0);
});

test('the terminal dialog keeps its keys: no focus move, no Tab trap', () => {
  const page = shell();
  const { modal, submit } = stopDialog(page.page);
  modal.setAttribute('data-static', '');
  page.open(null, modal);
  assert.equal(page.document.activeElement, page.document.body);
  page.document.activeElement = submit;
  assert.equal(page.key('Tab').prevented, false);
  page.key('Escape');
  assert.equal(page.page.modals.length, 1);
});
