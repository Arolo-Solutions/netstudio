/* Parts of a form page as tabs: the stack page (Identity, Tool, Members, Provisioning) and the
   template page (General, Image and resources, Access and services, Configuration). The
   nav is the book's .tabs, marked [data-page-tabs]. Without this script every panel shows, one
   under the other. The server marks the tabs with an error (`.has-error`) and names the first
   one (`data-first-tab`: StackForm.error_tabs, TemplateEditor.error_tabs). The first tab with
   an error opens first; otherwise the one in the address, or the one last used on this page
   (per browser tab).
   The side panels marked data-tab-side show with the tabs they name only. The count on the
   Provisioning tab is the server's (stack/partials/steps_count.html, sent again with the side
   panel "Values for the steps"). */
(function () {
  'use strict';
  var nav = document.querySelector('[data-page-tabs]');
  if (!nav) return;
  var buttons = Array.prototype.slice.call(nav.querySelectorAll('[data-tab-target]'));
  var key = 'stack-tab:' + location.pathname;

  function show(name) {
    buttons.forEach(function (b) {
      var on = b.getAttribute('data-tab-target') === name;
      b.classList.toggle('active', on);
      b.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    document.querySelectorAll('[data-tab]').forEach(function (p) { p.hidden = p.getAttribute('data-tab') !== name; });
    document.querySelectorAll('[data-tab-side]').forEach(function (p) { p.hidden = p.getAttribute('data-tab-side').split(' ').indexOf(name) < 0; });
    try { sessionStorage.setItem(key, name); } catch (e) { /* storage off */ }
  }

  buttons.forEach(function (b) {
    b.addEventListener('click', function () { show(b.getAttribute('data-tab-target')); });
  });
  // A link of the page that opens a tab (the Overview of a stack: "Edit the members").
  document.addEventListener('click', function (event) {
    var go = event.target.closest('[data-tab-go]');
    if (!go) return;
    event.preventDefault();
    show(go.getAttribute('data-tab-go'));
  });
  nav.hidden = false;
  var stored = '';
  try { stored = sessionStorage.getItem(key) || ''; } catch (e) { stored = ''; }
  var hash = location.hash.replace('#', '');
  var names = buttons.map(function (b) { return b.getAttribute('data-tab-target'); });
  var first = [nav.getAttribute('data-first-tab'), names.indexOf(hash) >= 0 ? hash : '', names.indexOf(stored) >= 0 ? stored : ''].filter(Boolean)[0] || names[0];
  show(first);
})();
