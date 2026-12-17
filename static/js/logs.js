/* The Logs dialog of a node: the search with its matches, the copy and the download of the
   lines, Next error. The lines come from the server (lab/partials/logs_result.html), drawn
   again by each read: the search is applied again after each swap. A new read when the number
   of lines or Live changes is the hx-trigger of the form. */
(function () {
  'use strict';

  var current = -1;

  function box() { return document.getElementById('logs-text'); }

  function texts() {
    var root = box();
    return root ? Array.prototype.slice.call(root.querySelectorAll('.lab-log-text')) : [];
  }

  /* Put each line back to its plain text, without the marks of a former search. */
  function clear() {
    texts().forEach(function (el) {
      if (el.querySelector('mark')) el.textContent = el.textContent;
    });
  }

  function marks() {
    var root = box();
    return root ? Array.prototype.slice.call(root.querySelectorAll('mark.lab-log-match')) : [];
  }

  /* Mark every match of the query (case ignored), open the folds that hold one, and say how
     many there are. */
  function search(query) {
    clear();
    current = -1;
    var count = document.querySelector('[data-logs-count]');
    query = (query || '').trim();
    if (!query) {
      if (count) count.textContent = '';
      return;
    }
    var needle = query.toLowerCase();
    var found = 0;
    texts().forEach(function (el) {
      var text = el.textContent;
      var lower = text.toLowerCase();
      var at = lower.indexOf(needle);
      if (at < 0) return;
      var parts = document.createDocumentFragment();
      var from = 0;
      while (at >= 0) {
        parts.appendChild(document.createTextNode(text.slice(from, at)));
        var mark = document.createElement('mark');
        mark.className = 'lab-log-match';
        mark.textContent = text.slice(at, at + needle.length);
        parts.appendChild(mark);
        found += 1;
        from = at + needle.length;
        at = lower.indexOf(needle, from);
      }
      parts.appendChild(document.createTextNode(text.slice(from)));
      el.textContent = '';
      el.appendChild(parts);
      var fold = el.closest('details');
      if (fold) fold.open = true;
    });
    if (count) count.textContent = found ? found + (found === 1 ? ' match' : ' matches') : 'no match';
    if (found) go(1);
  }

  /* Scroll to the next (step 1) or previous (step -1) match. */
  function go(step) {
    var all = marks();
    if (!all.length) return;
    if (all[current]) all[current].classList.remove('is-current');
    current = (current + step + all.length) % all.length;
    all[current].classList.add('is-current');
    all[current].scrollIntoView({ block: 'center' });
    var count = document.querySelector('[data-logs-count]');
    if (count) count.textContent = (current + 1) + ' / ' + all.length;
  }

  /* The first error line below the middle of the box, from the top again after the last. */
  function nextError() {
    var root = box();
    if (!root) return;
    var errors = Array.prototype.slice.call(root.querySelectorAll('.lab-log-line.is-error'));
    if (!errors.length) return;
    var middle = root.scrollTop + root.clientHeight / 2;
    var next = errors.find(function (line) { return line.offsetTop > middle + 1; }) || errors[0];
    var fold = next.closest('details');
    if (fold) fold.open = true;
    errors.forEach(function (line) { line.classList.remove('is-current'); });
    next.classList.add('is-current');
    root.scrollTop = next.offsetTop - root.clientHeight / 2;
  }

  function raw() {
    var area = document.querySelector('[data-logs-raw]');
    return area ? area.value : '';
  }

  function download(name) {
    var url = URL.createObjectURL(new Blob([raw() + '\n'], { type: 'text/plain' }));
    var link = document.createElement('a');
    link.href = url;
    link.download = name;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
  }

  document.addEventListener('click', function (e) {
    var target = e.target.closest('[data-logs-copy], [data-logs-download], [data-logs-next-error], [data-logs-prev], [data-logs-next-match]');
    if (!target) return;
    if (target.hasAttribute('data-logs-copy')) NS.copy(raw(), target);
    else if (target.hasAttribute('data-logs-download')) download(target.getAttribute('data-logs-download'));
    else if (target.hasAttribute('data-logs-next-error')) nextError();
    else if (target.hasAttribute('data-logs-prev')) go(-1);
    else go(1);
  });

  document.addEventListener('input', function (e) {
    if (e.target.matches('[data-logs-search]')) search(e.target.value);
  });

  /* Enter in the search goes to the next match, it does not read the log again. */
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' && e.target.matches('[data-logs-search]')) {
      e.preventDefault();
      go(e.shiftKey ? -1 : 1);
    }
  });

  document.addEventListener('htmx:afterSwap', function () {
    var input = document.querySelector('[data-logs-search]');
    if (input && input.value && box()) search(input.value);
  });
})();
