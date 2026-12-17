// Unit tests of the toasts of the shell (static/js/main.js): a success goes after a few
// seconds; an error, a warning and the end of an operation (`notify` with `sticky`) stay until
// their close button; at most five stay on screen. Run by `make js-test`.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const SOURCE = readFileSync(new URL('../../static/js/main.js', import.meta.url), 'utf8');

// A toast element as the template gives it: its icon holder, its text, its close button.
function toastElement(stack) {
  const icon = { classes: new Set(), classList: { add(c) { icon.classes.add(c); } } };
  const el = {
    removed: false,
    text: { textContent: '' },
    querySelector(selector) {
      if (selector === '.ns-toast__text') return el.text;
      if (selector === '.ok') return icon;
      if (selector === 'use') return { setAttribute() {} };
      return null;
    },
    remove() { el.removed = true; stack.items = stack.items.filter((item) => item !== el); },
    icon,
  };
  return el;
}

function shell() {
  const listeners = {};
  const timers = [];
  const stack = {
    items: [],
    appendChild(el) { stack.items.push(el); },
    querySelectorAll: () => stack.items.slice(),
  };
  const template = { content: { firstElementChild: { cloneNode: () => toastElement(stack) } } };
  const document = {
    documentElement: { getAttribute: () => 'light', setAttribute() {} },
    body: { classList: { add() {}, remove() {}, contains: () => false } },
    getElementById: (id) => (id === 'notify-container' ? stack : id === 'toast-template' ? template : null),
    querySelectorAll: () => [],
    addEventListener(name, fn) { (listeners[name] = listeners[name] || []).push(fn); },
  };
  const window = {
    matchMedia: () => ({ matches: false }),
    addEventListener() {},
    location: { href: 'http://testserver/', origin: 'http://testserver' },
  };
  vm.runInNewContext(SOURCE, {
    window,
    document,
    localStorage: { getItem: () => null, setItem() {} },
    setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; },
    CustomEvent: function CustomEvent() {},
    URL,
  });
  const notify = (detail) => listeners.notify.forEach((fn) => fn({ detail }));
  const click = (target) => listeners.click.forEach((fn) => fn({ target }));
  return { window, stack, timers, notify, click };
}

test('a success goes after a few seconds', () => {
  const page = shell();
  page.notify({ status: 'success', message: 'Layout saved' });
  assert.equal(page.stack.items.length, 1);
  assert.equal(page.timers.length, 1);
  assert.equal(page.timers[0].ms, 3500);
  page.timers[0].fn();
  assert.equal(page.stack.items.length, 0);
});

test('an error, a warning and the end of an operation stay until closed', () => {
  const page = shell();
  page.notify({ status: 'error', message: 'Restart of leaf2 failed' });
  page.notify({ status: 'warning', message: 'Bob redeploys the lab' });
  page.notify({ status: 'success', message: 'evpn-fabric: Start lab done', sticky: true });
  page.window.NetStudio.toast('The map stopped updating', 'error');
  assert.equal(page.stack.items.length, 4);
  assert.equal(page.timers.length, 0, 'no timer: they stay');
  const first = page.stack.items[0];
  page.click({ closest: (selector) => (selector === '[data-toast-close]' ? { closest: () => first } : null) });
  assert.ok(first.removed);
  assert.equal(page.stack.items.length, 3);
});

test('at most five toasts stay on screen, the oldest go first', () => {
  const page = shell();
  for (let i = 0; i < 7; i++) page.notify({ status: 'error', message: `error ${i}` });
  assert.deepEqual(page.stack.items.map((el) => el.text.textContent), ['error 2', 'error 3', 'error 4', 'error 5', 'error 6']);
});
