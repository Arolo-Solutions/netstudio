// Unit tests of the stack instances on the lab map (static/js/labmap.js): each
// instance is a NetMap group drawn collapsed; a click on it opens its panel, the + or Expand
// draws the members for the browser tab, the minus folds them. Run by `make js-test`.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const SOURCE = readFileSync(new URL('../../static/js/labmap.js', import.meta.url), 'utf8');

const MAP = {
  metadata: { topology_version: 1 },
  devices: [
    { id: 'node-1', status: 'up', tooltip: {}, position: { x: 0, y: 0 } },
    { id: 'node-2', status: 'up', tooltip: {}, position: { x: 80, y: 0 } },
  ],
  links: [],
  groups: [{ id: 'stack-5', name: 'collector1', devices: ['node-1', 'node-2'], collapsible: true, collapsed: true, highlighted: true, icon: 'server' }],
};

function element(extra = {}) {
  const listeners = {};
  return {
    hidden: false, disabled: false, isConnected: false, style: { setProperty() {} },
    classList: { toggle() {} }, listeners,
    addEventListener(name, fn) { listeners[name] = fn; },
    removeEventListener() {}, setAttribute() {}, matches: () => true,
    querySelector: () => element(), querySelectorAll: () => [],
    ...extra,
  };
}

async function draw(storage = new Map()) {
  const side = element();
  const container = element({
    getAttribute: () => 'map-config',
    querySelector: (selector) => (selector === '#map-side' ? side : element()),
  });
  const handlers = {};
  const loads = [];
  const collapsed = new Set();
  const ajax = [];
  const NetMap = function NetMap() {
    this.on = (name, fn) => { handlers[name] = fn; };
    this.load = (data) => {
      loads.push(JSON.parse(JSON.stringify(data)));
      collapsed.clear();
      (data.groups || []).forEach((g) => { if (g.collapsed) collapsed.add(g.id); });
    };
    this.getPositions = () => ({});
    this.updateDevice = () => {};
    this.fitToView = () => {};
    this.setTheme = () => {};
    this.isGroupCollapsed = (id) => collapsed.has(id);
    this.collapseGroup = (id) => collapsed.add(id);
    this.expandGroup = (id) => collapsed.delete(id);
  };
  let answers = 0;
  const context = {
    window: {
      NetStudioFit: { install() {}, spaceBelow: () => 0 },
      addEventListener() {},
      requestAnimationFrame() {},
      location: { pathname: '/', search: '' },
      htmx: { ajax: (method, url, options) => ajax.push([method, url, options.target]) },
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
      getElementById: () => ({ textContent: JSON.stringify({ mapUrl: '/labs/1/map.json', stateUrl: '/s', panelUrl: '/labs/1/map/panel', state: 'running' }) }),
      addEventListener() {},
      removeEventListener() {},
    },
    console, URL, setTimeout: () => 0, clearTimeout() {},
    getComputedStyle: () => ({ getPropertyValue: () => '' }),
    fetch: () => (answers++ ? new Promise(() => {}) : Promise.resolve({
      ok: true, headers: { get: () => 'application/json' },
      json: () => Promise.resolve(JSON.parse(JSON.stringify(MAP))),
    })),
    htmx: { onLoad: (fn) => { context.start = fn; } },
    NetMap: { NetMap },
  };
  vm.runInNewContext(SOURCE, context);
  context.start(container);
  await new Promise((resolve) => setImmediate(resolve));
  return { handlers, loads, collapsed, ajax, side, storage, labMap: container.labMap };
}

test('an instance is drawn collapsed; a click on it opens its panel', async () => {
  const map = await draw();
  assert.equal(map.loads[0].groups[0].collapsed, true);
  map.handlers['group:click']({ group: { id: 'stack-5' } });
  assert.deepEqual(map.ajax, [['GET', '/labs/1/map/panel?group=stack-5', '#map-side']]);
});

test('Expand in the panel draws the members, kept for the tab; the minus folds them', async () => {
  const map = await draw();
  const button = { getAttribute: () => 'stack-5' };
  map.side.listeners.click({ target: { closest: (selector) => (selector === '[data-map-expand]' ? button : null) } });
  assert.equal(map.collapsed.has('stack-5'), false);
  assert.deepEqual(JSON.parse(map.storage.get('ns-labmap-groups:/labs/1/map.json')), { 'stack-5': true });
  map.handlers['group:click']({ group: { id: 'stack-5' } });
  assert.equal(map.collapsed.has('stack-5'), true, 'a click on an expanded group folds it');
  assert.equal(map.ajax.length, 0, 'no panel request for the fold');
  assert.equal(map.storage.has('ns-labmap-groups:/labs/1/map.json'), false);
});

test('a member of the stack panel unfolds its group and keeps the panel open', async () => {
  const map = await draw();
  map.side.hidden = false;
  const link = { getAttribute: () => 'stack-5' };
  map.side.listeners.click({ target: { closest: (selector) => (selector === '[data-map-member-of]' ? link : null) } });
  assert.equal(map.collapsed.has('stack-5'), false, 'the group is drawn expanded');
  assert.deepEqual(JSON.parse(map.storage.get('ns-labmap-groups:/labs/1/map.json')), { 'stack-5': true });
  assert.equal(map.side.hidden, false, 'the panel of the member replaces the stack panel, it does not close');
});

test('an instance expanded in this tab comes back expanded; a gone one is forgotten', async () => {
  const storage = new Map([['ns-labmap-groups:/labs/1/map.json', JSON.stringify({ 'stack-5': true, 'stack-9': true })]]);
  const map = await draw(storage);
  assert.equal(map.loads[0].groups[0].collapsed, false);
  assert.deepEqual(JSON.parse(storage.get('ns-labmap-groups:/labs/1/map.json')), { 'stack-5': true });
});

test('the + of a collapsed instance unfolds it; the logo still opens the panel', async () => {
  const map = await draw();
  const plus = { target: { closest: (selector) => (selector === '.netmap-group-expand' ? {} : null) } };
  map.handlers['group:click']({ group: { id: 'stack-5' }, event: plus });
  assert.equal(map.collapsed.has('stack-5'), false, 'the + unfolds the instance');
  assert.equal(map.ajax.length, 0, 'no panel request for the unfold');
  assert.deepEqual(JSON.parse(map.storage.get('ns-labmap-groups:/labs/1/map.json')), { 'stack-5': true });
  map.handlers['group:click']({ group: { id: 'stack-5' }, event: plus });
  assert.equal(map.collapsed.has('stack-5'), true, 'the minus folds it again');
  const logo = { target: { closest: () => null } };
  map.handlers['group:click']({ group: { id: 'stack-5' }, event: logo });
  assert.deepEqual(map.ajax, [['GET', '/labs/1/map/panel?group=stack-5', '#map-side']], 'a click on the logo opens the panel');
});

test('a click on a node or a link asks for its panel by id only', async () => {
  // NetMap's own htmx option sent the whole serialized element: a link with both of its
  // devices went past gunicorn's request line limit (400 Bad Request).
  const map = await draw();
  map.handlers['device:click']({ device: { id: 'node-1', tooltip: { rows: [] } } });
  map.handlers['link:click']({ link: { id: 'link-15', _srcEp: { device: { id: 'node-1' } } } });
  assert.deepEqual(map.ajax, [
    ['GET', '/labs/1/map/panel?device=node-1', '#map-side'],
    ['GET', '/labs/1/map/panel?link=link-15', '#map-side'],
  ]);
});
