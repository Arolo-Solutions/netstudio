/* NetStudio shell glue: theme toggle, toasts, modals and the htmx hooks.
   Plain JavaScript because these handlers react to htmx events and HX-Trigger payloads
   (`notify`, `close-modal`) and use localStorage, which Hyperscript would only obscure. */
(function () {
  'use strict';

  /* A success toast goes after TOAST_MS; an error, a warning or a sticky one (the end of an
     operation, `notify` with `sticky`) stays until its close button. At most MAX_TOASTS stay
     on screen, the oldest go first. */
  var TOAST_MS = 3500;
  var MAX_TOASTS = 5;
  var root = document.documentElement;

  /* Theme: data-bs-theme on <html>, choice kept in localStorage `ar-theme` (theme.js reads it
     before the first paint). Pages with a map listen to `ns:theme` to follow. */
  function toggleTheme() {
    var next = root.getAttribute('data-bs-theme') === 'dark' ? 'light' : 'dark';
    root.setAttribute('data-bs-theme', next);
    try { localStorage.setItem('ar-theme', next); } catch (e) { /* storage disabled */ }
    document.dispatchEvent(new CustomEvent('ns:theme', { detail: { theme: next } }));
  }

  /* Rail: collapsed to its icons on a medium window (992 to 1279 px, a 1024 px laptop), so
     the admin tables keep their row actions in view; below 992 px the shell hides it behind
     the burger. A click on the collapse button is remembered (localStorage `ar-rail`) and wins
     at any width. */
  var RAIL_KEY = 'ar-rail';
  function storedRail() {
    try { return localStorage.getItem(RAIL_KEY); } catch (e) { return null; }
  }
  (function applyRail() {
    var stored = storedRail();
    var medium = window.matchMedia('(min-width: 992px) and (max-width: 1279.98px)').matches;
    /* A work surface (the studio, `data-rail-compact` on <body>) folds it under 1600 px too:
       the canvas needs the width more than the menu labels. */
    var body = document.body;
    var compact = typeof body.hasAttribute === 'function' && body.hasAttribute('data-rail-compact') &&
      window.matchMedia('(min-width: 992px) and (max-width: 1599.98px)').matches;
    if (stored === 'collapsed' || (stored !== 'expanded' && (medium || compact))) {
      document.body.classList.add('rail-collapsed');
    }
  })();

  /* Toasts: cloned from <template id="toast-template"> into #notify-container. */
  function dismissLater(toast) {
    setTimeout(function () { toast.remove(); }, TOAST_MS);
  }

  function stays(status, sticky) {
    return !!sticky || status === 'error' || status === 'warning';
  }

  function trim(stack) {
    var shown = stack.querySelectorAll('.ar-toast');
    for (var i = 0; i < shown.length - MAX_TOASTS; i++) shown[i].remove();
  }

  function toast(message, status, sticky) {
    var stack = document.getElementById('notify-container');
    var tpl = document.getElementById('toast-template');
    if (!stack || !tpl) return;
    var el = tpl.content.firstElementChild.cloneNode(true);
    el.querySelector('.ns-toast__text').textContent = message;
    if (status === 'error') {
      el.querySelector('.ok').classList.add('bad');
      el.querySelector('use').setAttribute('href', '#i-x');
    } else if (status === 'warning') {
      el.querySelector('.ok').classList.add('warn');
      el.querySelector('use').setAttribute('href', '#i-alert');
    }
    stack.appendChild(el);
    trim(stack);
    if (!stays(status, sticky)) dismissLater(el);
  }

  /* Dialogs and the keyboard: focus moves into a dialog when it opens (its first field, else
     its first button), Tab stays inside it, and the focus goes back to what opened it on close.
     Plain JavaScript: htmx and Hyperscript do not handle focus. The open dialog is the last
     `.ns-modal` of #modal-container, else a studio overlay (`.st-modal`, shown by the
     studio). A `data-static` dialog (the terminal) keeps its own keys and focus. */
  var FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]),' +
    ' select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
  var FIELD = 'input:not([disabled]):not([type="hidden"]):not([readonly]),' +
    ' select:not([disabled]), textarea:not([disabled]):not([readonly])';
  var opener = null;  // the element focused when the open dialog was asked for

  function shown(el) {
    return typeof el.getClientRects !== 'function' || el.getClientRects().length > 0;
  }

  function focusables(dialog) {
    return Array.prototype.filter.call(dialog.querySelectorAll(FOCUSABLE), shown);
  }

  /* Where the focus goes when `dialog` opens: a field marked invalid (a form sent back with
     errors), else [autofocus], else the first field, else the first button. */
  function initialTarget(dialog) {
    var groups = ['input.is-invalid, select.is-invalid, textarea.is-invalid', '[autofocus]',
      FIELD, 'button:not([disabled])'];
    for (var i = 0; i < groups.length; i++) {
      var found = Array.prototype.filter.call(dialog.querySelectorAll(groups[i]), shown);
      if (found.length) return found[0];
    }
    return null;
  }

  /* The element Tab (or Shift+Tab with `back`) moves to so that the focus stays among `items`,
     or null when the browser's own move already does. */
  function nextInCycle(items, active, back) {
    if (!items.length) return null;
    var index = items.indexOf(active);
    if (index === -1) return back ? items[items.length - 1] : items[0];
    if (back && index === 0) return items[items.length - 1];
    if (!back && index === items.length - 1) return items[0];
    return null;
  }

  function openDialog() {
    var container = document.getElementById('modal-container');
    var modals = container ? container.querySelectorAll('.ns-modal') : [];
    if (modals.length) return modals[modals.length - 1];
    return document.querySelector('.st-modal:not([hidden])');
  }

  function focusInto(dialog) {
    if (!dialog || dialog.hasAttribute('data-static')) return;
    var target = initialTarget(dialog);
    if (target && typeof target.focus === 'function') target.focus();
  }

  /* Back to what opened the dialog; when htmx redrew it meanwhile (the lab head after an
     action), to the element that took its place, found by id or data-action. A link of a
     closed menu gives the focus to the menu button. */
  function restoreFocus(el) {
    if (!el) return;
    if (!document.body.contains(el)) {
      var action = el.getAttribute && el.getAttribute('data-action');
      var key = el.id ? '#' + el.id : action ? '[data-action="' + action + '"]' : '';
      el = key ? document.querySelector(key) : null;
      if (!el) return;
    }
    var menu = el.closest && el.closest('details:not([open])');
    if (menu && menu.querySelector('summary')) el = menu.querySelector('summary');
    if (typeof el.focus === 'function') el.focus();
  }

  /* Modals: htmx loads them into #modal-container, as `.ns-modal` elements. `dismiss`: Escape
     or a click outside, which leave open a `data-static` modal (the terminal, whose keys and
     clicks belong to it; its cross closes it) and a modal whose fields were changed
     (`data-dirty`: its Cancel button closes it, so that a stray key does not lose the typing). */
  function closeModals(modalId, dismiss) {
    var container = document.getElementById('modal-container');
    if (!container) return;
    var closed = false;
    container.querySelectorAll('.ns-modal').forEach(function (m) {
      if (dismiss && (m.hasAttribute('data-static') || m.hasAttribute('data-dirty'))) return;
      if (!modalId || modalId === '*' || m.id === modalId) { m.remove(); closed = true; }
    });
    if (!container.querySelector('.ns-modal')) {
      document.body.classList.remove('ns-modal-open');
      if (closed) { restoreFocus(opener); opener = null; }
    }
  }

  /* A field of a dialog changed by the user: Escape and a click outside no longer close it. */
  function markDirty(e) {
    var dialog = e.target && e.target.closest && e.target.closest('.ns-modal');
    if (dialog) dialog.setAttribute('data-dirty', '');
  }
  document.addEventListener('input', markDirty);
  document.addEventListener('change', markDirty);

  /* The element that asks htmx for a dialog is the one to focus again when it closes; a
     request sent from inside an open dialog (its form) keeps the first opener. */
  document.addEventListener('htmx:beforeRequest', function (e) {
    var target = e.detail && e.detail.target;
    if (!target || target.id !== 'modal-container' || openDialog()) return;
    var active = document.activeElement;
    opener = active && active !== document.body ? active : (e.detail.elt || null);
  });

  /* A page restored from the back-forward cache shows what was true when it was left: after
     sign-out it would show a lab and its credentials again, after a delete a lab that is gone.
     Pages of signed-in users are sent with Cache-Control: no-store (NoStoreForUsersMiddleware);
     a browser that still restores one from memory gets a fresh load instead. */
  window.addEventListener('pageshow', function (e) {
    if (e.persisted) window.location.reload();
  });

  document.addEventListener('DOMContentLoaded', function () {
    /* The messages of the page itself: the successes go, the errors and warnings stay. */
    document.querySelectorAll('#notify-container .ar-toast').forEach(function (el) {
      if (!el.querySelector('.ok.bad, .ok.warn')) dismissLater(el);
    });
  });

  document.addEventListener('click', function (e) {
    if (e.target.closest('[data-theme-toggle]')) { toggleTheme(); return; }
    var close = e.target.closest('[data-toast-close]');
    if (close) { close.closest('.ar-toast').remove(); return; }
    if (e.target.closest('.ar-rail__toggle')) {
      // Hyperscript toggles the class on this click; the state after it is the choice.
      setTimeout(function () {
        var state = document.body.classList.contains('rail-collapsed') ? 'collapsed' : 'expanded';
        try { localStorage.setItem(RAIL_KEY, state); } catch (err) { /* storage disabled */ }
      }, 0);
    }
    var modal = e.target.closest('.ns-modal');
    if (modal && e.target === modal) {
      closeModals(modal.id || '*', true);
    } else if (modal && e.target.closest('[data-close]')) {
      e.preventDefault();
      closeModals(modal.id || '*');
    }
  });

  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') { closeModals('*', true); return; }
    if (e.key !== 'Tab') return;
    var dialog = openDialog();
    if (!dialog || dialog.hasAttribute('data-static')) return;
    var next = nextInCycle(focusables(dialog), document.activeElement, e.shiftKey);
    if (next) { e.preventDefault(); next.focus(); }
  });

  /* Tabs whose content htmx loads (the book's .tabs, marked [data-tabs]: lab, host, images,
     teams): the tab becomes active when its content arrives (a 2xx answer), so a failed
     request leaves the open tab as it was. A link elsewhere on the page opens a tab too,
     naming it with data-tab-for (the Configurations link of the map panel). Before the swap:
     a link inside the content swapped out no longer sends its events up to the document. */
  document.addEventListener('htmx:beforeSwap', function (e) {
    var elt = e.detail.requestConfig && e.detail.requestConfig.elt;  // the element clicked
    var status = e.detail.xhr.status;
    if (status < 200 || status >= 300 || !elt || !elt.closest) return;
    var tab = elt.closest('[data-tabs] .tab') ||
      (elt.getAttribute('data-tab-for') && document.getElementById(elt.getAttribute('data-tab-for')));
    var nav = tab && tab.closest('[data-tabs]');
    if (!nav) return;
    Array.prototype.forEach.call(nav.querySelectorAll('.tab'), function (t) {
      t.classList.toggle('active', t === tab);
      if (t.getAttribute('role') === 'tab') t.setAttribute('aria-selected', t === tab ? 'true' : 'false');
    });
  });

  /* htmx: a request that also changes the address bar (hx-push-url: the tabs) names that
     page in X-Page-URL, so that a session that expired meanwhile signs in back to it
     (/labs/5/?tab=nodes) rather than to the page it was sent from (LoginRequiredMixin). */
  document.addEventListener('htmx:configRequest', function (e) {
    var elt = e.detail.elt;
    var push = elt && elt.closest && elt.closest('[hx-push-url]');
    if (!push || push.getAttribute('hx-push-url') === 'false' || e.detail.verb !== 'get') return;
    var url = new URL(push.getAttribute('hx-push-url') === 'true' ? e.detail.path : push.getAttribute('hx-push-url'), window.location.href);
    if (url.origin === window.location.origin) e.detail.headers['X-Page-URL'] = url.pathname + url.search;
  });

  /* htmx: a menu (<details id=...>) the user opened stays open when a poll redraws the part of
     the page that holds it (the lab page redraws #lab-live every 2 s while an operation runs,
     with the "More actions" menu inside). A menu item closes its menu itself before its
     request (remove @open), so an action still closes it. */
  /* Morphed polls (hx-swap="morph:outerHTML", the idiomorph extension): the page is patched,
     not replaced. What the user changed stays: an open menu (details[open]), a log row they
     opened or closed (.ns-build-log hidden); a log they read at its end follows its new lines. */
  if (window.Idiomorph) {
    var cb = window.Idiomorph.defaults.callbacks;
    cb.beforeAttributeUpdated = function (name, node, mutation) {
      if (name === 'open' && node.tagName === 'DETAILS') return false;
      if (name === 'hidden' && node.classList && node.classList.contains('ns-build-log')) return false;
      if (name === 'aria-expanded' && node.hasAttribute && node.hasAttribute('data-build-log')) return false;
    };
    cb.beforeNodeMorphed = function (oldNode) {
      if (oldNode.classList && oldNode.classList.contains('ns-log')) {
        oldNode._atEnd = oldNode.scrollHeight - oldNode.scrollTop - oldNode.clientHeight < 8;
      }
    };
    cb.afterNodeMorphed = function (node) {
      if (node.classList && node.classList.contains('ns-log') && node._atEnd) {
        node.scrollTop = node.scrollHeight;
      }
    };
  }

  var openMenus = [];
  document.addEventListener('htmx:beforeSwap', function () {
    openMenus = Array.prototype.map.call(
      document.querySelectorAll('details[open][id]'), function (d) { return d.id; });
  });
  document.addEventListener('htmx:afterSwap', function () {
    openMenus.forEach(function (id) {
      var menu = document.getElementById(id);
      if (menu && !menu.open) menu.open = true;
    });
    openMenus = [];
  });

  /* htmx: swap 400, 403 and 422 responses too (form errors, refusals). */
  document.addEventListener('htmx:beforeSwap', function (e) {
    var status = e.detail.xhr.status;
    if (status === 400 || status === 403 || status === 422) {
      e.detail.shouldSwap = true;
      e.detail.isError = false;
    }
  });

  /* htmx: any other failed answer (404, 5xx) and a server that does not answer at all are not
     swapped, so without a toast the click would look ignored. Polls can fail every few
     seconds while the server is down: the same message is not stacked twice. */
  function errorToast(message) {
    var stack = document.getElementById('notify-container');
    var shown = stack && Array.prototype.some.call(
      stack.querySelectorAll('.ns-toast__text'),
      function (el) { return el.textContent === message; });
    if (!shown) toast(message, 'error');
  }

  function failureMessage(status) {
    /* A 404 is also what a lab answers once it is no longer shared with the user. */
    if (status === 404) return 'Not found. It may have been deleted, or you no longer have access to it. Reload the page.';
    if (status >= 500) return 'NetStudio could not handle this request (error ' + status + '). Try again later.';
    return 'The request failed (error ' + status + ').';
  }

  document.addEventListener('htmx:responseError', function (e) {
    errorToast(failureMessage(e.detail.xhr ? e.detail.xhr.status : 0));
  });

  document.addEventListener('htmx:sendError', function () {
    errorToast('Server unreachable. Check your connection, then try again.');
  });

  document.addEventListener('htmx:afterSwap', function (e) {
    if (e.detail.target && e.detail.target.id === 'modal-container' &&
        e.detail.target.querySelector('.ns-modal')) {
      document.body.classList.add('ns-modal-open');
      var dialog = openDialog();
      // A form sent back with its errors holds what the user typed: keep it guarded.
      var status = e.detail.xhr ? e.detail.xhr.status : 200;
      if (dialog && (status === 400 || status === 422)) dialog.setAttribute('data-dirty', '');
      focusInto(dialog);
    }
  });

  /* Server-to-client events sent in HX-Trigger (apps/core/htmx.py). */
  document.addEventListener('notify', function (e) {
    var d = e.detail || {};
    if (d.message) toast(d.message, d.status, d.sticky);
  });

  document.addEventListener('close-modal', function (e) {
    closeModals((e.detail && e.detail.modal_id) || '*');
  });

  window.NetStudio = {
    toast: toast,
    closeModals: closeModals,
    dialogs: { initialTarget: initialTarget, nextInCycle: nextInCycle, restoreFocus: restoreFocus },
  };
})();
