/* Upload of the pack page: drop several files on the zone, or choose them;
   the list of the chosen names shows, and "Name in the pack" is offered for a single file only
   (several files keep their own names). Without this script the form works as a plain upload. */
(function () {
  'use strict';
  var form = document.querySelector('[data-drop]');
  if (!form) return;
  var input = form.querySelector('input[type=file]');
  var chosen = form.querySelector('[data-drop-chosen]');
  var nameBox = form.querySelector('[data-drop-name]');
  form.classList.add('is-ready');

  function show() {
    var files = Array.prototype.slice.call(input.files || []);
    chosen.textContent = files.length ? files.map(function (f) { return f.name; }).join(', ') : '';
    nameBox.hidden = files.length > 1;
    if (files.length > 1) nameBox.querySelector('input').value = '';
  }
  input.addEventListener('change', show);
  ['dragenter', 'dragover'].forEach(function (type) {
    form.addEventListener(type, function (e) { e.preventDefault(); form.classList.add('is-over'); });
  });
  ['dragleave', 'drop'].forEach(function (type) {
    form.addEventListener(type, function () { form.classList.remove('is-over'); });
  });
  form.addEventListener('drop', function (e) {
    e.preventDefault();
    if (!e.dataTransfer || !e.dataTransfer.files.length) return;
    input.files = e.dataTransfer.files;
    show();
  });
  show();
})();
