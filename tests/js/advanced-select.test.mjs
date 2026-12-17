// Unit tests of the advanced select (static/js/advanced-select.js), run by `make js-test`.
import { test } from 'node:test';
import assert from 'node:assert/strict';

import { filterOptions, moveActive } from '../../static/js/advanced-select.js';

const OPTIONS = [
  { label: 'ghcr.io/nokia/srlinux:25.7.1', meta: 'Nokia · SR Linux' },
  { label: 'cisco/n9kv:10.4', meta: 'Cisco · N9Kv' },
  { label: 'alice', meta: '' },
];

test('every word must be in the label or the meta, case ignored', () => {
  assert.deepEqual(filterOptions(OPTIONS, ''), OPTIONS);
  assert.deepEqual(filterOptions(OPTIONS, 'NOKIA linux').map((o) => o.label), ['ghcr.io/nokia/srlinux:25.7.1']);
  assert.deepEqual(filterOptions(OPTIONS, 'cisco 10.4').map((o) => o.label), ['cisco/n9kv:10.4']);
  assert.deepEqual(filterOptions(OPTIONS, 'nokia cisco'), []);
});

test('the active row moves in the list and stops at its ends', () => {
  assert.equal(moveActive(-1, 0, 1), -1);
  assert.equal(moveActive(-1, 3, 1), 0);
  assert.equal(moveActive(-1, 3, -1), 2);
  assert.equal(moveActive(2, 3, 1), 2);
  assert.equal(moveActive(0, 3, -1), 0);
  assert.equal(moveActive(1, 3, 'first'), 0);
  assert.equal(moveActive(1, 3, 'last'), 2);
});
