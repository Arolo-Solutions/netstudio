// Unit tests of the SVG export of the lab map (static/js/mapexport.js): the computed style of each live element lands on its copy, elements not displayed are
// dropped. Run by `make js-test`; mapexport.js is a plain script run in a vm context, on a small
// fake DOM. The whole file is checked in a browser.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const SOURCE = readFileSync(new URL('../../static/js/mapexport.js', import.meta.url), 'utf8');

function load() {
  const window = {};
  vm.runInNewContext(SOURCE, { window });
  return window.NetStudioMapExport;
}

// A live element (computed style in `style`) and its copy (records setAttribute, can be removed).
function pair(style, kids = []) {
  const live = { style, children: kids.map((k) => k.live) };
  const copy = { attrs: {}, children: kids.map((k) => k.copy) };
  copy.setAttribute = (name, value) => { copy.attrs[name] = value; };
  copy.children.forEach((child) => {
    child.parentNode = { removeChild: (node) => copy.children.splice(copy.children.indexOf(node), 1) };
  });
  return { live, copy };
}

const styleOf = (el) => ({ getPropertyValue: (name) => el.style[name] || '' });

test('the computed colours, stroke and font of the screen are inlined', () => {
  const { inline } = load();
  const line = pair({ display: 'inline', fill: 'none', stroke: 'rgb(136, 136, 136)', 'stroke-width': '2px' });
  const label = pair({ display: 'inline', fill: 'rgb(51, 51, 51)', 'font-family': 'system-ui, sans-serif', 'font-size': '11px' });
  const root = pair({ display: 'block' }, [line, label]);
  assert.equal(inline(root.live, root.copy, styleOf), true);
  assert.equal(line.copy.attrs.style, 'fill:none;stroke:rgb(136, 136, 136);stroke-width:2px');
  assert.equal(label.copy.attrs.style, 'fill:rgb(51, 51, 51);font-family:system-ui, sans-serif;font-size:11px');
});

test('an element not displayed (a selection box, a hidden status) is dropped, its siblings kept', () => {
  const { inline } = load();
  const hidden = pair({ display: 'none', fill: 'blue' });
  const shown = pair({ display: 'inline', fill: 'red' });
  const after = pair({ display: 'inline', fill: 'green' });
  const root = pair({ display: 'block' }, [hidden, shown, after]);
  inline(root.live, root.copy, styleOf);
  assert.deepEqual(root.copy.children.map((c) => c.attrs.style), ['fill:red', 'fill:green']);
});

test('the styles that make links and labels readable are all copied', () => {
  const { PROPS } = load();
  for (const name of ['fill', 'stroke', 'stroke-width', 'stroke-dasharray', 'opacity', 'font-family', 'font-size', 'text-anchor', 'dominant-baseline']) {
    assert.ok(PROPS.includes(name), name);
  }
  assert.ok(!PROPS.includes('display'));
});

// Draw.io export: mxGraph XML that diagrams.net opens.
const DATA = {
  devices: [
    { id: 'd1', name: 'r1', type: 'router', position: { x: 100, y: 100 } },
    { id: 'd2', name: 'web<1>', type: 'tpl-7', position: { x: 300, y: 100 } },
  ],
  links: [
    { id: 'l1', source: { device: 'd1', interface: 'e1-1' }, target: { device: 'd2', interface: 'eth1' } },
    { id: 'l2', source: { device: 'd1', interface: 'e1-2' }, target: { device: 'gone', interface: 'eth1' } },
  ],
};

test('drawio: a shape per node at its position on screen, its name escaped', () => {
  const xml = load().drawio(DATA, { d1: { x: 124, y: 80 } }, 'lab & co');
  assert.match(xml, /^<\?xml version="1.0" encoding="UTF-8"\?>\n<mxfile host="NetStudio"><diagram id="netstudio" name="lab &amp; co">/);
  // Centre (124, 80) from the screen, 48 x 48: top left (100, 56).
  assert.match(xml, /<mxCell id="n0" value="r1" style="[^"]*shape=mxgraph\.cisco\.routers\.router;" vertex="1" parent="1"><mxGeometry x="100" y="56" width="48" height="48"/);
  // No position on screen: its own; an icon draw.io has no shape for is a rounded box.
  assert.match(xml, /<mxCell id="n1" value="web&lt;1&gt;" style="rounded=1;[^"]*" vertex="1" parent="1"><mxGeometry x="276" y="76"/);
});

test('drawio: a link is an edge with its two interface names; a link to no node is left out', () => {
  const xml = load().drawio(DATA, {}, 'lab');
  assert.match(xml, /<mxCell id="l0" style="[^"]*" edge="1" parent="1" source="n0" target="n1">/);
  assert.match(xml, /<mxCell id="l0a" value="e1-1" [^>]*parent="l0"><mxGeometry x="-0.7" relative="1"/);
  assert.match(xml, /<mxCell id="l0b" value="eth1" [^>]*parent="l0"><mxGeometry x="0.7" relative="1"/);
  assert.doesNotMatch(xml, /id="l1"/);
});
