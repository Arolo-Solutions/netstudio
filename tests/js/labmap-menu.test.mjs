// Unit tests of the lab map canvas (static/js/labmap.js: NetMap options and the node menu
// adapter), run by `make js-test` with `node --test`. labmap.js is a plain script: it
// runs in a vm context with a stub NetMap that records the options it is built with.
// Which node actions the menu offers, and why one is disabled, is the server's rule
// (netmap.node_menu, apps/labs/tests/test_map.py MapMenuTests).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const SOURCE = readFileSync(new URL('../../static/js/labmap.js', import.meta.url), 'utf8');

// An element that accepts what LabMap does to it, out of the page (isConnected false).
function stubElement(extra = {}) {
  return {
    hidden: false,
    isConnected: false,
    style: { setProperty() {} },
    classList: { toggle() {} },
    addEventListener() {},
    removeEventListener() {},
    setAttribute() {},
    matches: () => true,
    querySelector: () => stubElement(),
    querySelectorAll: () => [],
    ...extra,
  };
}

/* The LabMap and NetMap options of a map drawn with `config` (map_config of
   apps/labs/views/common.py). */
function mapOf(config) {
  let options = null;
  let start = null;
  const container = stubElement({ getAttribute: () => 'map-config', labMap: undefined });
  const document = {
    hidden: false,
    fullscreenElement: null,
    documentElement: { getAttribute: () => 'light' },
    body: stubElement({ contains: () => true }),
    getElementById: () => ({ textContent: JSON.stringify(config) }),
    addEventListener() {},
    removeEventListener() {},
  };
  const window = {
    NetStudioFit: { install() {}, spaceBelow: () => 0 },
    addEventListener() {},
    location: { pathname: '/', search: '' },
  };
  const context = {
    window,
    document,
    console,
    URL,
    setTimeout: () => 0,
    clearTimeout() {},
    getComputedStyle: () => ({ getPropertyValue: () => '' }),
    fetch: () => new Promise(() => {}), // map.json never answers: the test sets the devices
    htmx: { onLoad: (fn) => { start = fn; } },
    NetMap: {
      NetMap: function NetMap(opts) {
        options = opts;
        this.on = () => {};
      },
    },
  };
  vm.runInNewContext(SOURCE, context);
  start(container);
  assert.ok(options, 'labmap.js built a NetMap');
  return { options, labMap: container.labMap };
}

const BASE = {
  name: 'dc-fabric',
  mapUrl: '/labs/1/map.json',
  stateUrl: '/labs/1/map-state.json',
  panelUrl: '/labs/1/map/panel',
  key: 'running.0.',
};
const ROUTER = { id: 'node-7', name: 'leaf1' };

// The menu items, copied out of the vm context (its arrays have another prototype).
function items(menu, device = ROUTER) {
  const { options, labMap } = mapOf(BASE);
  if (menu) labMap.devices[device.id] = { menu };
  return JSON.parse(JSON.stringify(options.contextMenu.device(device)));
}

test('the menu draws the actions the server sends: a dialog each, or disabled', () => {
  const menu = items([
    { id: 'restart', label: 'Restart…', url: '/labs/1/restart-node?node=7', disabled: false, title: '' },
    { id: 'extract', label: 'Extract configuration (the lab is not running)', url: null, disabled: true, title: 'the lab is not running' },
  ]);
  assert.equal(menu[0].label, 'leaf1');
  assert.deepEqual(menu[1].htmx, { url: '/labs/1/map/panel?device={id}', method: 'GET', target: '#map-side', swap: 'innerHTML' });
  assert.equal(menu[2].type, 'divider');
  assert.deepEqual(menu[3], { id: 'restart', label: 'Restart…', htmx: { url: '/labs/1/restart-node?node=7', method: 'GET', target: '#modal-container', swap: 'innerHTML' } });
  assert.deepEqual(menu[4], { id: 'extract', label: 'Extract configuration (the lab is not running)', disabled: true });
});

test('no action sent (a reader, the management network): title and Details only', () => {
  assert.deepEqual(items([]).map((item) => item.id || item.type), ['title', 'details']);
  assert.deepEqual(items(null, { id: 'mgmt', name: 'mgmt' }).map((item) => item.id || item.type), ['title', 'details']);
});

test('interface names are drawn at each end of every link, without hovering', () => {
  const { options } = mapOf(BASE);
  assert.equal(options.interfaceLabels, 'always');
  assert.equal(options.draggable, true); // session-only layout
});

test('booting is a status of its own, blue, apart from paused (amber) and running', () => {
  const status = JSON.parse(JSON.stringify(mapOf(BASE).options.status));
  assert.deepEqual(Object.keys(status).sort(), ['booting', 'degraded', 'down', 'maintenance', 'unknown', 'up']);
  assert.notEqual(status.booting.color, status.maintenance.color, 'the legend tells them apart');
  assert.notEqual(status.booting.color, status.up.color);
});
