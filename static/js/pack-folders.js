/* Page of a pack source: a click on the caret of a folder opens or closes its line. What the
   folder holds (steps and files) is read by htmx the first time (`hx-get`, `click once`, the
   server partial pack/partials/source_preview.html), then kept. When NetStudio does not answer
   (network, 5xx: htmx swaps nothing), the server-rendered "Try again" line under it is shown; a
   Git error comes back in the partial with its own "Read it again". The folder named in the
   address (#folder-x, after an Add) opens by itself. */
(function () {
  'use strict';

  function toggle(button) {
    var card = button.closest('.pk');
    var body = card && card.querySelector('.pk__body');
    if (!body) return;
    var open = body.hidden;
    body.hidden = !open;
    card.classList.toggle('is-open', open);
    button.setAttribute('aria-expanded', open ? 'true' : 'false');
    button.querySelector('.pv-caret').textContent = open ? '▾' : '▸';
  }

  document.addEventListener('click', function (e) {
    var button = e.target.closest && e.target.closest('[data-folder-toggle]');
    if (button && !button.disabled) toggle(button);
  });

  /* Show or hide the "Try again" line of a folder after each read of its content. */
  document.addEventListener('htmx:afterRequest', function (e) {
    var target = e.detail.target;
    if (!target || !target.classList.contains('pv-content')) return;
    var failed = target.parentNode.querySelector('.pv-failed');
    if (failed) failed.hidden = e.detail.successful;
    var wait = target.querySelector('.pv-wait');
    if (wait) wait.hidden = !e.detail.successful;
  });

  document.addEventListener('DOMContentLoaded', function () {
    if (!location.hash || location.hash.indexOf('#folder-') !== 0) return;
    var card = document.getElementById(decodeURIComponent(location.hash.slice(1)));
    var button = card && card.querySelector('[data-folder-toggle]');
    /* A real click: htmx (loaded before) reads the folder, the listener above opens it. */
    if (button && !button.disabled) button.click();
  });
})();
