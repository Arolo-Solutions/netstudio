/* The studio requests (static/js/studio/api.js): the CSRF token read at each request, and the
   htmx redirect of an expired session. */
import test from 'node:test';
import assert from 'node:assert/strict';

import { csrfToken, isExpiredRedirect } from '../../static/js/studio/api.js';

function fakeDocument(cookie, pageToken) {
  const attrs = { 'hx-headers': JSON.stringify({ 'X-CSRFToken': pageToken }) };
  return {
    cookie,
    body: { getAttribute: (k) => attrs[k] ?? null, setAttribute: (k, v) => { attrs[k] = v; } },
    attrs,
  };
}

test('a sign-in in another tab rotated the token: the cookie wins, the page token follows', () => {
  const doc = fakeDocument('theme=dark; csrftoken=NEW123', 'OLD456');
  assert.equal(csrfToken(doc), 'NEW123');
  assert.equal(JSON.parse(doc.attrs['hx-headers'])['X-CSRFToken'], 'NEW123', 'htmx requests send the new token too');
});

test('no csrftoken cookie: the token the page was rendered with', () => {
  assert.equal(csrfToken(fakeDocument('theme=dark', 'PAGE')), 'PAGE');
});

const answer = (headers) => ({ getResponseHeader: (k) => headers[k] ?? null });

test('an HX-Redirect to the login page for an expired session is recognised', () => {
  assert.equal(isExpiredRedirect(answer({ 'HX-Redirect': '/login/?next=/labs/7/studio&expired=1' })), true);
});

test('any other answer or redirect is not an expiry', () => {
  assert.equal(isExpiredRedirect(answer({})), false);
  assert.equal(isExpiredRedirect(answer({ 'HX-Redirect': '/labs/7/?tab=access' })), false);
  assert.equal(isExpiredRedirect(answer({ 'HX-Redirect': '/login/?next=/labs/7/studio' })), false);
  assert.equal(isExpiredRedirect(null), false);
});
