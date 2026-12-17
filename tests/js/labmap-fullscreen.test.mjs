// Unit tests of the full screen of the lab map (static/js/labmap.js): the whole page goes full
// screen and the map box is pinned over it, so that dialogs and toasts stay visible; Escape or
// the browser's own exit unpin it. Run by `make js-test`.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const SOURCE = readFileSync(new URL('../../static/js/labmap.js', import.meta.url), 'utf8');

function classes() {
  const set = new Set();
  return {
    set,
    toggle(name, on) { if (on) set.add(name); else set.delete(name); },
    contains: (name) => set.has(name),
  };
}

function element(extra = {}) {
  const listeners = {};
  const attributes = {};
  return {
    hidden: false,
    isConnected: true,
    style: { setProperty() {} },
    classList: classes(),
    listeners,
    attributes,
    addEventListener(name, fn) { listeners[name] = fn; },
    removeEventListener() {},
    setAttribute(name, value) { attributes[name] = value; },
    getBoundingClientRect: () => ({ top: 0 }),
    querySelector: () => element(),
    querySelectorAll: () => [],
    ...extra,
  };
}

// A lab map whose browser grants full screen or not (`grant`); `modal` is a dialog open.
function draw({ grant = true, modal = false } = {}) {
  const buttons = {};
  const container = element({
    getAttribute: () => 'map-config',
    matches: () => true,
    querySelector: (selector) => {
      buttons[selector] = buttons[selector] || element();
      return buttons[selector];
    },
  });
  const docListeners = {};
  const document = {
    hidden: false,
    fullscreenElement: null,
    documentElement: {
      getAttribute: () => 'light',
      requestFullscreen() {
        if (!grant) return Promise.reject(new Error('refused'));
        document.fullscreenElement = document.documentElement;
        return Promise.resolve();
      },
    },
    exitFullscreen() {
      document.fullscreenElement = null;
      docListeners.fullscreenchange();
      return Promise.resolve();
    },
    body: element({ contains: () => true }),
    getElementById: () => ({ textContent: JSON.stringify({ mapUrl: '/labs/1/map.json', stateUrl: '/s', state: 'running' }) }),
    querySelector: () => (modal ? {} : null),
    addEventListener(name, fn) { docListeners[name] = fn; },
    removeEventListener() {},
  };
  const NetMap = function NetMap() {
    this.on = () => {};
    this.load = () => {};
    this.getPositions = () => ({});
    this.fitToView = () => {};
  };
  const context = {
    window: {
      NetStudioFit: { install() {}, spaceBelow: () => 0 },
      addEventListener() {},
      removeEventListener() {},
      requestAnimationFrame() {},
      sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
      innerHeight: 900,
      scrollY: 0,
    },
    document,
    console,
    setTimeout: () => 0,
    clearTimeout() {},
    getComputedStyle: () => ({ getPropertyValue: () => '' }),
    fetch: () => new Promise(() => {}),
    htmx: { onLoad: (fn) => { context.start = fn; } },
    NetMap: { NetMap },
  };
  vm.runInNewContext(SOURCE, context);
  context.start(container);
  return { container, document, docListeners, button: buttons['[data-map-fullscreen]'] };
}

test('full screen takes the whole page and pins the map box over it', async () => {
  const map = draw();
  map.button.listeners.click();
  await Promise.resolve();
  assert.equal(map.document.fullscreenElement, map.document.documentElement, 'the page, not the box');
  assert.ok(map.container.classList.contains('is-full'));
  assert.ok(map.document.body.classList.contains('lab-map-full'));
  assert.equal(map.button.attributes['aria-pressed'], 'true');
  map.button.listeners.click(); // Exit full screen
  assert.equal(map.document.fullscreenElement, null);
  assert.ok(!map.container.classList.contains('is-full'));
  assert.equal(map.button.attributes['aria-pressed'], 'false');
});

test('leaving full screen with the browser (Escape) unpins the map', async () => {
  const map = draw();
  map.button.listeners.click();
  await Promise.resolve();
  map.document.fullscreenElement = null;
  map.docListeners.fullscreenchange();
  assert.ok(!map.container.classList.contains('is-full'));
});

test('a refused full screen keeps the map pinned to the window, Escape unpins it', async () => {
  const map = draw({ grant: false });
  map.button.listeners.click();
  await Promise.resolve();
  assert.equal(map.document.fullscreenElement, null);
  assert.ok(map.container.classList.contains('is-full'));
  map.docListeners.keydown({ key: 'Escape' });
  assert.ok(!map.container.classList.contains('is-full'));
});

test('Escape closes an open dialog first, the map stays pinned', async () => {
  const map = draw({ grant: false, modal: true });
  map.button.listeners.click();
  await Promise.resolve();
  map.docListeners.keydown({ key: 'Escape' });
  assert.ok(map.container.classList.contains('is-full'));
});
