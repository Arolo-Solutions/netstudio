// Unit tests of the session layout of the lab map (static/js/labmap.js): dragged nodes keep their place for the browser tab (sessionStorage), across a reload of
// map.json, and "Reset layout" puts back the positions of the studio. Run by `make js-test`.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const SOURCE = readFileSync(new URL('../../static/js/labmap.js', import.meta.url), 'utf8');

const MAP = {
  metadata: { topology_version: 1 },
  devices: [
    { id: 'node-1', status: 'up', tooltip: {}, position: { x: 0, y: 0 } },
    { id: 'node-2', status: 'up', tooltip: {}, position: { x: 100, y: 0 } },
  ],
  links: [],
};

function element(extra = {}) {
  const listeners = {};
  return {
    hidden: false,
    disabled: false,
    isConnected: false,
    style: { setProperty() {} },
    classList: { toggle() {} },
    listeners,
    addEventListener(name, fn) { listeners[name] = fn; },
    removeEventListener() {},
    setAttribute() {},
    matches: () => true,
    querySelector: () => element(),
    querySelectorAll: () => [],
    ...extra,
  };
}

// A lab map on a stub NetMap that keeps positions; `storage` is the sessionStorage of the tab.
async function draw(storage = new Map(), saveAnswer = { ok: true, body: { saved: 1 } }) {
  const reset = element();
  const save = element();
  const posts = [];
  const toasts = [];
  const buttons = {};
  const container = element({
    getAttribute: () => 'map-config',
    querySelector: (selector) => {
      if (selector === '[data-map-reset]') return reset;
      if (selector === '[data-map-save]') return save;
      buttons[selector] = buttons[selector] || element();
      return buttons[selector];
    },
  });
  const handlers = {};
  const positions = {};
  const fits = [];
  const NetMap = function NetMap() {
    this.on = (name, fn) => { handlers[name] = fn; };
    this.load = (data) => data.devices.forEach((d) => { positions[d.id] = { ...d.position }; });
    this.getPositions = () => JSON.parse(JSON.stringify(positions));
    this.updateDevice = (id, change) => { if (change.position) positions[id] = { ...change.position }; };
    this.fitToView = () => fits.push(true);
    this.setTheme = () => {};
  };
  let answers = 0;
  const context = {
    window: {
      NetStudioFit: { install() {}, spaceBelow: () => 0 },
      NetStudio: { toast: (message, kind) => toasts.push([message, kind || 'success']) },
      addEventListener() {},
      requestAnimationFrame() {},
      location: { pathname: '/', search: '' },
      sessionStorage: {
        getItem: (key) => (storage.has(key) ? storage.get(key) : null),
        setItem: (key, value) => storage.set(key, value),
        removeItem: (key) => storage.delete(key),
      },
    },
    document: {
      hidden: false,
      documentElement: { getAttribute: () => 'light' },
      body: element({ contains: () => true }),
      getElementById: () => ({ textContent: JSON.stringify({ mapUrl: '/labs/1/map.json', stateUrl: '/s', layoutUrl: '/labs/1/map/layout', state: 'running' }) }),
      addEventListener() {},
      removeEventListener() {},
    },
    console,
    URL,
    setTimeout: () => 0,
    clearTimeout() {},
    getComputedStyle: () => ({ getPropertyValue: () => '' }),
    fetch: (url, options = {}) => (options.method === 'POST' ? (posts.push([url, JSON.parse(options.body)]), Promise.resolve({
      ok: saveAnswer.ok,
      json: () => Promise.resolve(saveAnswer.body),
    })) : answers++ ? new Promise(() => {}) : Promise.resolve({
      ok: true,
      headers: { get: () => 'application/json' },
      json: () => Promise.resolve(JSON.parse(JSON.stringify(MAP))),
    })),
    htmx: { onLoad: (fn) => { context.start = fn; } },
    NetMap: { NetMap },
  };
  vm.runInNewContext(SOURCE, context);
  context.start(container);
  await new Promise((resolve) => setImmediate(resolve));
  return { handlers, positions, reset, save, posts, toasts, storage, fits, labMap: container.labMap };
}

test('a dragged node is kept for the tab, the reset button turns on', async () => {
  const map = await draw();
  assert.equal(map.reset.disabled, true);
  map.handlers['device:dragend']({ device: { id: 'node-1' }, x: 40.4, y: 60.6 });
  assert.equal(map.reset.disabled, false);
  assert.deepEqual(JSON.parse(map.storage.get('ns-labmap-layout:/labs/1/map.json')), { 'node-1': { x: 40, y: 61 } });
  // A click (drag end without a move) changes nothing.
  map.handlers['device:dragend']({ device: { id: 'node-2' }, x: 100, y: 0 });
  assert.deepEqual(Object.keys(JSON.parse(map.storage.get('ns-labmap-layout:/labs/1/map.json'))), ['node-1']);
});

test('the layout comes back on the next drawing of the same lab, a gone node is forgotten', async () => {
  const storage = new Map([['ns-labmap-layout:/labs/1/map.json', JSON.stringify({ 'node-1': { x: 7, y: 9 }, 'node-9': { x: 1, y: 1 } })]]);
  const map = await draw(storage);
  assert.deepEqual(map.positions['node-1'], { x: 7, y: 9 });
  assert.deepEqual(map.positions['node-2'], { x: 100, y: 0 });
  assert.deepEqual(JSON.parse(storage.get('ns-labmap-layout:/labs/1/map.json')), { 'node-1': { x: 7, y: 9 } });
  assert.equal(map.reset.disabled, false);
});

test('Reset layout puts back the studio positions, forgets the layout and fits', async () => {
  const storage = new Map([['ns-labmap-layout:/labs/1/map.json', JSON.stringify({ 'node-1': { x: 7, y: 9 } })]]);
  const map = await draw(storage);
  map.labMap.resetLayout();
  assert.deepEqual(map.positions['node-1'], { x: 0, y: 0 });
  assert.equal(storage.has('ns-labmap-layout:/labs/1/map.json'), false);
  assert.equal(map.reset.disabled, true);
  assert.ok(map.fits.length >= 2); // the first fit of the drawing, then the one of the reset
});

test('moving a node back to its studio place drops it from the layout', async () => {
  const map = await draw();
  map.handlers['device:dragend']({ device: { id: 'node-2' }, x: 150, y: 20 });
  map.handlers['device:dragend']({ device: { id: 'node-2' }, x: 100.2, y: 0.1 });
  assert.equal(map.storage.has('ns-labmap-layout:/labs/1/map.json'), false);
  assert.equal(map.reset.disabled, true);
});

test('Save layout sends the moved nodes, then they are the saved positions', async () => {
  const map = await draw();
  assert.equal(map.save.disabled, true);
  map.handlers['device:dragend']({ device: { id: 'node-1' }, x: 40, y: 60 });
  assert.equal(map.save.disabled, false);
  map.labMap.saveLayout();
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(map.posts, [['/labs/1/map/layout', { positions: { 'node-1': { x: 40, y: 60 } } }]]);
  assert.equal(map.storage.has('ns-labmap-layout:/labs/1/map.json'), false);
  assert.equal(map.save.disabled, true);
  assert.equal(map.reset.disabled, true);
  // Reset now goes back to the saved place, not the old one.
  map.handlers['device:dragend']({ device: { id: 'node-1' }, x: 90, y: 90 });
  map.labMap.resetLayout();
  assert.deepEqual(map.positions['node-1'], { x: 40, y: 60 });
  assert.deepEqual(map.toasts[0], ['Layout saved for everyone', 'success']);
});

test('a refused save keeps the layout of the tab and says why', async () => {
  const map = await draw(new Map(), { ok: false, body: { error: 'node-9 is not a node of lab: reload the map.' } });
  map.handlers['device:dragend']({ device: { id: 'node-1' }, x: 40, y: 60 });
  map.labMap.saveLayout();
  await new Promise((resolve) => setImmediate(resolve));
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(map.storage.has('ns-labmap-layout:/labs/1/map.json'), true);
  assert.equal(map.save.disabled, false);
  assert.deepEqual(map.toasts[0], ['node-9 is not a node of lab: reload the map.', 'error']);
});
