// Unit tests of the resource charts (static/js/usage-charts.js):
// how the lines of a chart look. Which lines a chart has, the limit band and the empty texts
// are the server's (apps/hosts/metrics/services/charts.py, apps/hosts/tests/metrics/test_charts.py).
// Run by `make js-test`; usage-charts.js is a plain script run in a vm context without a DOM,
// NetStudioUsage.seriesOf is its pure part.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const SOURCE = readFileSync(new URL('../../static/js/usage-charts.js', import.meta.url), 'utf8');
const PALETTE = {
  blue: '#3B82F6',
  fore: '#71717A',
  categorical: ['#3B82F6', '#172754', '#71717A'],
  categoricalExtended: ['#3B82F6', '#0EA5A4', '#EA580C', '#7C3AED', '#DB2777', '#65A30D'],
};

function seriesOf(chart) {
  const window = {};
  vm.runInNewContext(SOURCE, { window });
  return JSON.parse(JSON.stringify(window.NetStudioUsage.seriesOf(chart, PALETTE)));
}

const points = (...values) => values.map((v, i) => [i * 60000, v]);

test('a stack draws its nodes in their own colours, the limit dashed and transparent', () => {
  const memory = seriesOf({
    stacked: true,
    series: [
      { name: 'leaf1', role: 'part', data: points(100, 200) },
      { name: 'leaf2', role: 'part', data: points(200, 200) },
      { name: 'Memory limit', role: 'limit', data: points(700, 600), limit: points(1000, 1000) },
    ],
  });
  assert.deepEqual(memory.series.map((s) => s.name), ['leaf1', 'leaf2', 'Memory limit']);
  assert.deepEqual(memory.colors, ['#3B82F6', '#0EA5A4', '#71717A']);
  assert.deepEqual(memory.dashes, [0, 0, 6]);
  // The tooltip of the limit shows the limit itself, not the band.
  assert.deepEqual(memory.limits['2'], points(1000, 1000));
  assert.deepEqual(memory.opacity, [0.55, 0.55, 0]);
});

test('past the palette, stacked parts take the brand colours, then the hues again dashed', () => {
  const series = Array.from({ length: 10 }, (_, i) => ({ name: `n${i}`, role: 'part', data: points(i) }));
  const cpu = seriesOf({ stacked: true, series });
  assert.equal(new Set(cpu.colors.slice(0, 8)).size, 8);
  assert.deepEqual(cpu.colors.slice(6, 8), ['#172754', '#71717A']);
  assert.deepEqual(cpu.dashes, [0, 0, 0, 0, 0, 0, 0, 0, 5, 5]);
});

test('a host draws the machine as a thick line, then one line per lab', () => {
  const cpu = seriesOf({
    stacked: false,
    series: [
      { name: 'Machine', role: 'total', data: points(12, 14) },
      { name: 'dc-fabric', role: 'part', data: points(2, 3) },
    ],
  });
  assert.deepEqual(cpu.colors, ['#172754', '#3B82F6']);
  assert.deepEqual(cpu.widths, [3, 1.75]);
  assert.deepEqual(cpu.opacity, [1, 1]);
});

test('the tooltip lists the nodes by usage, the limit and the total last', () => {
  const window = {};
  vm.runInNewContext(SOURCE, { window });
  const order = (values, fixed) => Array.from(window.NetStudioUsage.tooltipOrder(values, fixed));
  // ce-1 2.4 GB, collector 103 MB, edge-1 2.5 GB, maestro null, Memory limit (band) last.
  assert.deepEqual(
    order([2.4e9, 1.03e8, 2.5e9, null, 1.7e10], [false, false, false, false, true]),
    [2, 3, 1, 4, 10],
  );
  // Same values keep the order of the server.
  assert.deepEqual(order([5, 5, 7], [false, false, false]), [2, 3, 1]);
  const lines = seriesOf({
    stacked: false,
    series: [
      { name: 'Total', role: 'total', data: points(3) },
      { name: 'leaf1', role: 'part', data: points(1) },
    ],
  });
  assert.deepEqual(lines.fixed, [true, false]);
});
