/* Studio calls to the JSON API of the lab (apps/labs/views/api.py).

   A refused access (403, 404) or an expired session (302 to the login page) answers with HTML,
   not JSON: every answer that is not JSON becomes `{ok: false, message}`
   with a message that tells the user to reload the page, so the studio never parses a page,
   and `notJson: true`, so the studio can keep the edits before the user signs in again. */

/* The CSRF token read at each request: the csrftoken cookie first, because a sign-in (in
   another tab, after the session expired) rotates it and the token the page was rendered with
   is refused from then on. The page token of the htmx requests (body hx-headers) is
   brought up to date too, so the start and Apply now dialogs of the studio keep working. */
export function csrfToken(doc = document) {
  const cookie = (doc.cookie || '').split(';').map((c) => c.trim()).find((c) => c.startsWith('csrftoken='));
  let headers = {};
  try {
    headers = JSON.parse(doc.body.getAttribute('hx-headers') || '{}');
  } catch (e) {
    headers = {};
  }
  const token = cookie ? decodeURIComponent(cookie.slice('csrftoken='.length)) : headers['X-CSRFToken'] || '';
  if (token && headers['X-CSRFToken'] !== token) {
    doc.body.setAttribute('hx-headers', JSON.stringify({ ...headers, 'X-CSRFToken': token }));
  }
  return token;
}

/* True when an htmx answer sends the page to the login page because the session expired: the
   ``HX-Redirect`` of LoginRequiredMixin, with ``expired=1`` (apps/core/mixins.py). The studio
   stops it while it has unsaved changes, see Editor.bindExpiry. */
export function isExpiredRedirect(xhr) {
  const url = (xhr && xhr.getResponseHeader && xhr.getResponseHeader('HX-Redirect')) || '';
  if (!url) return false;
  try {
    const parsed = new URL(url, 'http://studio.invalid');
    return parsed.searchParams.get('expired') === '1';
  } catch (e) {
    return false;
  }
}

const NOT_JSON = 'Your session has expired or your access to this lab changed: reload the page.';

/* Send `body` as JSON; resolves to {ok, status, data, message}. Never rejects. */
export async function sendJSON(method, url, body) {
  let response;
  try {
    response = await fetch(url, {
      method,
      credentials: 'same-origin',
      redirect: 'manual',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'application/json',
        'X-CSRFToken': csrfToken(),
      },
      body: JSON.stringify(body),
    });
  } catch (e) {
    return { ok: false, status: 0, data: null, message: 'The server cannot be reached.' };
  }
  const type = response.headers.get('Content-Type') || '';
  if (response.type === 'opaqueredirect' || !type.includes('application/json')) {
    return { ok: false, status: response.status, data: null, message: NOT_JSON, notJson: true };
  }
  let data = null;
  try {
    data = await response.json();
  } catch (e) {
    return { ok: false, status: response.status, data: null, message: NOT_JSON, notJson: true };
  }
  return {
    ok: response.ok,
    status: response.status,
    data,
    message: response.ok ? '' : (data && data.error) || `The server answered ${response.status}.`,
  };
}
