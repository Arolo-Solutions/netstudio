/* Images Library: a repository with several tags is one row
   that opens to its tags. A click on the row or its chevron button (keyboard: Enter, Space)
   toggles it; what the user opened or closed stays so when the table reloads (pull poll,
   filters, row actions).
   Builds tab: the "Steps and log" button opens the log row of a build; it stays open while
   the pane polls every 3 s (the poll replaces the whole pane, rows rendered closed). */
(function () {
  var state = {};

  function tagRows(table, repo) {
    return table.querySelectorAll('tr[data-group="' + CSS.escape(repo) + '"]');
  }

  function setOpen(row, open) {
    var repo = row.getAttribute('data-repo');
    row.classList.toggle('open', open);
    var button = row.querySelector('[aria-expanded]');
    if (button) button.setAttribute('aria-expanded', open ? 'true' : 'false');
    tagRows(row.closest('table'), repo).forEach(function (tr) { tr.hidden = !open; });
    state[repo] = open;
  }

  var logs = {};

  function setLog(button, open) {
    var id = button.getAttribute('data-build-log');
    var row = document.getElementById(id);
    if (row) row.hidden = !open;
    button.setAttribute('aria-expanded', open ? 'true' : 'false');
    logs[id] = open;
  }

  document.addEventListener('click', function (event) {
    var button = event.target.closest('[data-build-log]');
    if (button) {
      setLog(button, button.getAttribute('aria-expanded') !== 'true');
      return;
    }
    var row = event.target.closest('tr.ns-repo-row');
    if (!row || event.target.closest('a, form, input, select')) return;
    setOpen(row, !row.classList.contains('open'));
  });

  document.addEventListener('htmx:afterSwap', function (event) {
    if (!event.target || !event.target.querySelectorAll) return;
    event.target.querySelectorAll('tr.ns-repo-row').forEach(function (row) {
      var repo = row.getAttribute('data-repo');
      if (Object.prototype.hasOwnProperty.call(state, repo)) setOpen(row, state[repo]);
    });
    // An outerHTML swap fires on the replaced element: look in the whole document.
    document.querySelectorAll('[data-build-log]').forEach(function (button) {
      var id = button.getAttribute('data-build-log');
      if (logs[id]) setLog(button, true);
    });
  });
})();
