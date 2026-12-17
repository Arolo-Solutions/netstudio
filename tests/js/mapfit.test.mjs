// Unit tests of NetStudioFit.spaceBelow (static/js/mapfit.js), the space the page keeps under the
// lab map box (labmap.js fitHeight), run by `make js-test` with `node --test`. mapfit.js is a
// plain script: it runs in a vm context with a small fake DOM.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const SOURCE = readFileSync(new URL('../../static/js/mapfit.js', import.meta.url), 'utf8');

// An element with a box (top, bottom) and computed styles, linked to its parent and siblings.
function el(top, bottom, style = {}, children = []) {
  const node = { top, bottom, style: { display: 'block', position: 'static', ...style }, children };
  node.getBoundingClientRect = () => ({ top: node.top, bottom: node.bottom });
  children.forEach((child, i) => {
    child.parentElement = node;
    child.nextElementSibling = children[i + 1] || null;
  });
  return node;
}

function load(body) {
  const window = {};
  const context = {
    window,
    document: { body },
    getComputedStyle: (node) => node.style,
  };
  vm.runInNewContext(SOURCE, context);
  return window.NetStudioFit.spaceBelow;
}

// The lab page: body > shell (fills the window, min-height: 100vh) > main (24 px padding) >
// head, map box. The box ends at `boxBottom`, the shell at the window bottom (768).
function page(boxBottom, extra = []) {
  const box = el(292, boxBottom);
  const main = el(0, boxBottom + 24, { paddingBottom: '24px' }, [el(0, 280, { marginBottom: '12px' }), box, ...extra]);
  const shell = el(0, 768, {}, [main]);
  const body = el(0, 768, {}, [shell]);
  shell.parentElement = body;
  body.parentElement = {};
  return { body, box };
}

test('a box too small still leaves only the padding under it, so it can grow again', () => {
  const { body, box } = page(400); // 364 px of empty shell under the box
  assert.equal(load(body)(box), 24);
});

test('the space below does not depend on the box height', () => {
  const small = page(400);
  const large = page(720);
  assert.equal(load(small.body)(small.box), load(large.body)(large.box));
});

test('a sibling under the box and its margin count, a hidden or floating one does not', () => {
  const extra = [
    el(732, 752, { marginBottom: '8px' }),
    el(0, 900, { display: 'none' }),
    el(0, 900, { position: 'absolute' }),
  ];
  const { body, box } = page(720, extra);
  assert.equal(load(body)(box), 40 + 24); // 752 + 8 - 720, then the main padding
});

test('a sibling beside the box does not count', () => {
  const { body, box } = page(720, [el(292, 900)]);
  assert.equal(load(body)(box), 24);
});

// NetStudioFit.capPadding: the padding of a fit capped at MAX_FIT_ZOOM, computed as NetMap fits
// (min((width - 2p) / box.width, (height - 2p) / box.height)).
function fitApi() {
  const window = {};
  vm.runInNewContext(SOURCE, { window, document: {}, getComputedStyle: () => ({}) });
  return window.NetStudioFit;
}

function fitZoom(box, width, height, padding) {
  return Math.min((width - 2 * padding) / box.width, (height - 2 * padding) / box.height);
}

test('one node: the padding brings the fit down to the zoom cap, not below it by much', () => {
  const { capPadding, MAX_FIT_ZOOM } = fitApi();
  const box = { x: -30, y: -20, width: 60, height: 50 };
  const padding = capPadding(box, 900, 600);
  assert.ok(fitZoom(box, 900, 600, padding) <= MAX_FIT_ZOOM);
  assert.ok(fitZoom(box, 900, 600, padding - 1) > MAX_FIT_ZOOM, 'the smallest such padding');
});

test('a large topology keeps the default padding: its fit is already under the cap', () => {
  const { capPadding } = fitApi();
  assert.equal(capPadding({ x: 0, y: 0, width: 2000, height: 300 }, 900, 600), 50);
});

test('the binding side decides: a wide box in a tall canvas', () => {
  const { capPadding, MAX_FIT_ZOOM } = fitApi();
  const box = { x: 0, y: 0, width: 300, height: 40 };
  const padding = capPadding(box, 800, 1000);
  assert.equal(padding, 138); // (800 - 1.75 * 300) / 2, rounded up: the width binds
  assert.ok(fitZoom(box, 800, 1000, padding) <= MAX_FIT_ZOOM);
});

test('nothing to fit: no padding', () => {
  const { capPadding } = fitApi();
  assert.equal(capPadding(null, 900, 600), null);
  assert.equal(capPadding({ width: 0, height: 0 }, 900, 600), null);
  assert.equal(capPadding({ width: 10, height: 10 }, 0, 600), null);
});

// scrollsItself: the wheel over the side panel of the map (#map-side) scrolls the panel, the map
// keeps the wheel elsewhere for its zoom (issue #2).
function box(overflowY, scrollHeight, clientHeight, parent) {
  return { nodeType: 1, style: { overflowY }, scrollHeight, clientHeight, parentElement: parent };
}

function scrollsItself() {
  const window = {};
  vm.runInNewContext(SOURCE, { window, document: {}, getComputedStyle: (node) => node.style });
  return window.NetStudioFit.scrollsItself;
}

test('the wheel over a side panel with a scroll bar is left to the panel', () => {
  const container = box('hidden', 600, 600, null);
  const side = box('auto', 1200, 500, container);
  const row = box('visible', 20, 20, side);
  assert.equal(scrollsItself()(row, container), true);
});

test('the wheel over the drawing or a panel without a scroll bar stays with the map', () => {
  const container = box('hidden', 600, 600, null);
  const svg = box('visible', 600, 600, container);
  const side = box('auto', 300, 300, container);
  assert.equal(scrollsItself()(svg, container), false);
  assert.equal(scrollsItself()(box('visible', 20, 20, side), container), false);
});
