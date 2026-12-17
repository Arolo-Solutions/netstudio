// Unit tests of the web terminal glue (static/js/terminal.js),
// run by `make js-test` with `node --test`. terminal.js is a plain script: it runs in a vm
// context without a DOM, and its pure parts are read from window.NetStudioTerminal.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const SOURCE = readFileSync(new URL('../../static/js/terminal.js', import.meta.url), 'utf8');

function load() {
  const window = {};
  vm.runInNewContext(SOURCE, { window, atob: (s) => Buffer.from(s, 'base64').toString('latin1') });
  return window.NetStudioTerminal;
}

// A timer the test runs by hand.
function manualTimer() {
  const queue = [];
  const timer = (fn, delay) => queue.push({ fn, delay });
  timer.run = async () => {
    while (queue.length) {
      queue.shift().fn();
      await new Promise((resolve) => setImmediate(resolve));
    }
  };
  timer.delays = () => queue.map((item) => item.delay);
  return timer;
}

test('keystrokes are gathered and sent one call at a time, in order', async () => {
  const { InputQueue } = load();
  const sent = [];
  const timer = manualTimer();
  const queue = new InputQueue((text) => { sent.push(text); return Promise.resolve(204); }, timer);
  queue.push('l');
  queue.push('s');
  queue.push('\r');
  await timer.run();
  assert.deepEqual(sent, ['ls\r']);
});

test('a long paste is split, surrogate pairs kept whole', async () => {
  const { InputQueue, MAX_INPUT_CHARS } = load();
  const sent = [];
  const timer = manualTimer();
  const queue = new InputQueue((text) => { sent.push(text); return Promise.resolve(204); }, timer);
  const text = 'a'.repeat(MAX_INPUT_CHARS - 1) + '\u{1F600}' + 'b';
  queue.push(text);
  await timer.run();
  assert.equal(sent.join(''), text);
  assert.equal(sent.length, 2);
  assert.equal(sent[0].length, MAX_INPUT_CHARS - 1);
});

test('429 sends the same text again later, 409 stops', async () => {
  const { InputQueue } = load();
  const sent = [];
  const answers = [429, 204, 409];
  const timer = manualTimer();
  const queue = new InputQueue((text) => { sent.push(text); return Promise.resolve(answers.shift()); }, timer);
  queue.push('x');
  await timer.run();
  assert.deepEqual(sent, ['x', 'x']);
  queue.push('y');
  await timer.run();
  queue.push('z');
  await timer.run();
  assert.deepEqual(sent, ['x', 'x', 'y']);
  assert.equal(queue.stopped, true);
});

test('a network error keeps the text for the next try', async () => {
  const { InputQueue } = load();
  let fail = true;
  const sent = [];
  const timer = manualTimer();
  const queue = new InputQueue((text) => {
    sent.push(text);
    if (fail) { fail = false; return Promise.reject(new Error('offline')); }
    return Promise.resolve(204);
  }, timer);
  queue.push('show ver\r');
  await timer.run();
  assert.deepEqual(sent, ['show ver\r', 'show ver\r']);
});

test('chunks are decoded to bytes, UTF-8 left to xterm', () => {
  const { decodeChunks } = load();
  const atob = (s) => Buffer.from(s, 'base64').toString('latin1');
  const bytes = decodeChunks([Buffer.from('é').toString('base64').slice(0, 4), Buffer.from('ok').toString('base64')], atob);
  assert.deepEqual(Array.from(bytes), [0xc3, 0xa9, 0x6f, 0x6b]);
});

test('reads back off after failures, at most 10 s', () => {
  const { retryDelay } = load();
  assert.deepEqual([0, 1, 2, 3, 4, 5, 9].map(retryDelay), [0, 1000, 2000, 4000, 8000, 10000, 10000]);
});

test('the packet lines of a capture are counted across chunks', () => {
  const { PacketCounter } = load();
  const counter = new PacketCounter();
  counter.feed('tcpdump: listening on eth1, link-type EN10MB\r\n15:55:08.954315 IP 10.0.6.0 > 10.0.6.1: ICMP');
  assert.equal(counter.count, 0);
  assert.equal(counter.feed(' echo request\r\n15:55:0'), 1);
  assert.equal(counter.feed('8.956224 IP 10.0.6.1 > 10.0.6.0: ICMP echo reply\r\n2 packets captured\r\n'), 2);
});
