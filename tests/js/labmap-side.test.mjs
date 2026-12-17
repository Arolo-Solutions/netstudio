// Unit tests of the side panel of the lab map (static/js/labmap.js): when a panel opens, the
// map moves (NetMap panTo) so that the node, link or stack instance clicked stays in view beside
// the panel, with the width the panel covers as the inset. Run by `make js-test`.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const SOURCE = readFileSync(new URL('../../static/js/labmap.js', import.meta.url), 'utf8');

function element(extra = {}) {
  const listeners = {};
  const attributes = {};
  return {
    hidden: false,
    isConnected: true,
    style: { setProperty() {} },
    classList: { toggle() {}, contains: () => false },
    listeners,
    attributes,
    addEventListener(name, fn) { listeners[name] = fn; },
    removeEventListener() {},
    setAttribute(name, value) { attributes[name] = value; },
    hasAttribute: (name) => name in attributes,
    getBoundingClientRect: () => ({ top: 0 }),
    querySelector: () => element(),
    querySelectorAll: () => [],
    ...extra,
  };
}

// A lab map 1150 px wide, 100 px from the left of the window; its side panel is 320 px wide,
// 12 px from the left edge of the map.
function draw({ panTo } = {}) {
  const side = element({
    hidden: true,
    getBoundingClientRect: () => (side.hidden
      ? { left: 0, right: 0, width: 0 }
      : { left: 112, right: 432, width: 320 }),
  });
  const container = element({
    getAttribute: () => 'map-config',
    matches: () => true,
    getBoundingClientRect: () => ({ top: 0, left: 100, width: 1150, height: 600 }),
    querySelector: (selector) => (selector === '#map-side' ? side : element()),
  });
  const pans = [];
  const fits = [];
  const NetMap = function NetMap() {
    this.on = () => {};
    this.load = () => {};
    this.getPositions = () => ({});
    // Copies: objects made inside the vm context are not deep-equal to the test's own.
    const copy = (value) => (value === undefined ? value : JSON.parse(JSON.stringify(value)));
    this.fitToView = (options) => { fits.push(copy(options)); return this; };
    this.panTo = panTo || ((target, options) => { pans.push([target, copy(options)]); return this; });
  };
  const context = {
    window: {
      NetStudioFit: { install() {}, spaceBelow: () => 0 },
      htmx: { ajax() {} },
      addEventListener() {},
      requestAnimationFrame() {},
      sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
      innerHeight: 900,
      scrollY: 0,
    },
    document: {
      hidden: false,
      documentElement: { getAttribute: () => 'light' },
      body: element({ contains: () => true }),
      getElementById: () => ({ textContent: JSON.stringify({ mapUrl: '/m', stateUrl: '/s', panelUrl: '/p' }) }),
      querySelector: () => null,
      addEventListener() {},
      removeEventListener() {},
    },
    console,
    URLSearchParams,
    TypeError,
    setTimeout: () => 0,
    clearTimeout() {},
    getComputedStyle: () => ({ getPropertyValue: () => '' }),
    fetch: () => new Promise(() => {}),
    htmx: { onLoad: (fn) => { context.start = fn; } },
    NetMap: { NetMap },
  };
  vm.runInNewContext(SOURCE, context);
  context.start(container);
  // The panel swapped in by htmx, asked for by `path`, from `elt` (a refresh carries
  // data-map-refresh).
  const swap = (path, elt = element()) => side.listeners['htmx:afterSwap']({
    detail: { requestConfig: { elt, path }, pathInfo: { requestPath: path } },
  });
  return { labMap: container.labMap, side, pans, fits, swap };
}

test('a node panel moves the map by the width the panel covers', () => {
  const map = draw();
  map.swap('/p?device=node-4');
  assert.equal(map.side.hidden, false);
  assert.deepEqual(map.pans, [['node-4', { insets: { left: 332 }, animate: true }]]);
});

test('a link, a stack instance and a member of a stack panel are kept in view too', () => {
  const map = draw();
  map.swap('/p?link=link-7');
  map.swap('/p?group=stack-2');
  map.swap('/labs/3/map/panel?device=node-9');
  assert.deepEqual(map.pans.map((p) => p[0]), ['link-7', 'stack-2', 'node-9']);
});

test('a panel that draws itself again does not move the map', () => {
  const map = draw();
  const refresh = element();
  refresh.setAttribute('data-map-refresh', '');
  map.swap('/p?device=node-4', refresh);
  assert.deepEqual(map.pans, []);
});

test('a refit without animation (size change, full screen) brings the element back', () => {
  const map = draw();
  map.swap('/p?device=node-4');
  map.labMap.map.fitToView({ animate: false });
  assert.deepEqual(map.pans[1], ['node-4', { insets: { left: 332 }, animate: false }]);
  assert.deepEqual(map.fits, [{ animate: false }], 'the fit itself still runs');
  // The Fit to view of the user shows the whole lab: no pan after it.
  map.labMap.map.fitToView();
  assert.equal(map.pans.length, 2);
  // A closed panel covers nothing.
  map.side.hidden = true;
  map.labMap.map.fitToView({ animate: false });
  assert.equal(map.pans.length, 2);
});

test('an element the map does not draw leaves the map as it is', () => {
  const map = draw({ panTo: () => { throw new Error('panTo: unknown id "mgmt-3"'); } });
  assert.doesNotThrow(() => map.swap('/p?device=mgmt-3'));
  assert.equal(map.side.hidden, false);
});
