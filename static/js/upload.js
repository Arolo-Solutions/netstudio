/* Image archive uploader. JavaScript, not htmx: the file is sliced in the
   browser and sent in chunks (PUT /images/uploads/<id>/chunk?offset=N), which htmx cannot do.

   The upload lives in this script, not in the dialog: closing the dialog ("Continue in
   background") keeps it running, and opening the dialog again shows its progress. Selecting
   the same file again after a drop (or in a new session) resumes it: the server answers the
   POST with the upload of that file still receiving, and its received_bytes.

   The same uploader sends the vendor disk image of a build: the root element
   carries data-upload-purpose="vendor_file".

   Once the server has the whole file, what follows is the server's: the status box
   (GET /images/uploads/<id>/status, image/partials/upload_status.html) asks for itself while the
   file is verified; its last answer sends the toast and `image-added` (the library table
   reloads) or `vendor-upload-ready` (the build dialog takes the file). A hidden copy of the box
   in the page announces it, so it goes on when the dialog is closed. "Discard" of an
   unfinished upload is an hx-delete.

   A dropped connection shows in the dialog: "Connection lost" while the browser is offline
   (the retry waits for it to come back), then "retrying in N s"; the first POST is retried
   the same way. A chunk with no progress for
   STALL_MS is aborted and retried, so a connection that hangs without an error is seen too. */
(function () {
  'use strict';

  var MAX_RETRIES = 6;     // network errors in a row before giving up (2, 4, 8... s apart)
  var STALL_MS = 20000;    // a chunk without any progress for this long is aborted and retried

  var current = null;      // {file, state, urls, xhr, sentAtStart, startedAt, running, ...}

  function csrfToken() {
    try {
      return JSON.parse(document.body.getAttribute('hx-headers') || '{}')['X-CSRFToken'] || '';
    } catch (e) { return ''; }
  }

  function root() { return document.querySelector('[data-uploader]'); }

  function part(name) {
    var r = root();
    return r ? r.querySelector('[data-upload-' + name + ']') : null;
  }

  var formatBytes = window.NS.formatBytes;

  function formatEta(seconds) {
    if (!isFinite(seconds) || seconds <= 0) return '';
    if (seconds < 60) return 'less than a minute left';
    var minutes = Math.round(seconds / 60);
    return 'about ' + minutes + ' minute' + (minutes > 1 ? 's' : '') + ' left';
  }

  /* One request; resolves with {status, data} (data is null when the body is not JSON). */
  function request(method, url, body, onProgress) {
    return new Promise(function (resolve) {
      var xhr = new XMLHttpRequest();
      if (current && body instanceof Blob) current.xhr = xhr;
      xhr.open(method, url);
      xhr.setRequestHeader('X-CSRFToken', csrfToken());
      xhr.setRequestHeader('Accept', 'application/json');
      if (body instanceof Blob) xhr.setRequestHeader('Content-Type', 'application/octet-stream');
      else if (body) xhr.setRequestHeader('Content-Type', 'application/json');
      if (onProgress) xhr.upload.onprogress = function (e) { onProgress(e.loaded); };
      xhr.onload = function () {
        var data = null;
        try { data = JSON.parse(xhr.responseText); } catch (e) { data = null; }
        resolve({ status: xhr.status, data: data });
      };
      xhr.onerror = xhr.onabort = xhr.ontimeout = function () { resolve({ status: 0, data: null }); };
      xhr.send(body || null);
    });
  }


  /* Wait ``ms`` for a retry, showing the countdown; the browser coming back online (or the
     user cancelling) ends the wait early. While the browser is offline, wait for it. */
  function waitRetry(upload, ms) {
    return new Promise(function (resolve) {
      var done = false;
      var ticker = setInterval(render, 1000);
      function finish() {
        if (done) return;
        done = true;
        clearInterval(ticker);
        clearTimeout(timer);
        upload.wake = null;
        upload.retryAt = 0;
        resolve();
      }
      var timer = setTimeout(function () {
        if (navigator.onLine === false && !upload.cancelled) return;  // keep waiting
        finish();
      }, ms);
      upload.retryAt = Date.now() + ms;
      upload.wake = finish;
      render();
    });
  }

  /* The text of a dropped connection, or "" when the upload is not retrying. */
  function connectionText(upload) {
    if (!upload.retries) return '';
    if (navigator.onLine === false) {
      return 'Connection lost. Waiting for the network: the upload goes on by itself when it is back.';
    }
    var seconds = Math.max(0, Math.ceil((upload.retryAt - Date.now()) / 1000));
    return 'Connection lost, ' + (upload.retryAt && seconds > 0 ? 'retrying in ' + seconds + ' s' : 'retrying now') +
      ' (attempt ' + upload.retries + ' of ' + MAX_RETRIES + '). Nothing received is lost.';
  }

  /* Show the state of the current upload in the dialog (or the upload page), if open. */
  function render() {
    var r = root();
    if (!r) return;
    var error = part('error');
    var running = !!(current && current.running);
    // While an upload runs: "Cancel upload" and "Continue in background". Before a file is
    // selected and once the upload ended (added, or refused): only the idle label (Close).
    var background = document.querySelector('[data-upload-background]');
    if (background) { background.hidden = !running; background.disabled = !running; }
    document.querySelectorAll('[data-upload-cancel]').forEach(function (button) {
      button.textContent = running ? 'Cancel upload' : (button.getAttribute('data-idle-label') || 'Close');
    });
    // An archive upload and a vendor file upload each show in their own dialog only.
    var other = current && (r.getAttribute('data-upload-purpose') || 'archive') !== current.purpose;
    var status = part('status');
    if (!current || other || !current.statusUrl) {
      status.hidden = true;
      status.removeAttribute('data-loaded');
      status.replaceChildren();
    }
    if (!current || other) { part('progress').hidden = true; error.hidden = true; return; }
    if (current.statusUrl) {
      // The server has the whole file: its status box, drawn by the server, once per dialog.
      part('progress').hidden = true;
      error.hidden = true;
      if (part('retry')) part('retry').hidden = true;
      if (status.getAttribute('data-loaded') !== current.statusUrl && window.htmx) {
        status.setAttribute('data-loaded', current.statusUrl);
        window.htmx.ajax('GET', current.statusUrl, { target: status, swap: 'innerHTML' });
      }
      status.hidden = false;
      return;
    }
    var s = current.state || { received_bytes: 0, size_bytes: current.file.size, status: 'receiving' };
    var message = current.error || '';
    error.hidden = !message;
    part('error-text').textContent = message || '';
    if (message && !running) {
      // A final refusal: only the error, no progress or resume hint left behind.
      part('progress').hidden = true;
      if (part('retry')) part('retry').hidden = true;
      return;
    }
    var sent = Math.min(s.size_bytes, s.received_bytes + (current.inFlight || 0));
    var meter = part('meter');
    var text = part('text');
    part('progress').hidden = false;
    part('name').textContent = current.file.name;
    part('bytes').textContent = formatBytes(sent) + ' of ' + formatBytes(s.size_bytes);
    var percent = s.size_bytes ? Math.floor(sent * 100 / s.size_bytes) : 0;
    var elapsed = (Date.now() - current.startedAt) / 1000;
    var rate = elapsed > 2 ? (sent - current.sentAtStart) / elapsed : 0;
    var eta = rate > 0 ? formatEta((s.size_bytes - sent) / rate) : '';
    meter.value = percent;
    text.textContent = percent + '%' + (eta ? ', ' + eta : '') + (current.resumed ? ' (resumed)' : '') +
      '. If the connection drops, select the same file again: the upload resumes where it stopped.';
    var retry = part('retry');
    if (retry) {
      var lost = s.status === 'receiving' && current.running ? connectionText(current) : '';
      retry.hidden = !lost;
      part('retry-text').textContent = lost;
    }
  }

  function fail(message) {
    current.error = message;
    current.running = false;
    render();
  }

  /* The server has the whole file: nothing is left to send or cancel. A hidden copy of its
     status box in the page asks for it until it is settled and announces the end (toast,
     library or build dialog), even with the dialog closed or another upload started; the
     dialog shows its own copy (render). */
  function follow(upload) {
    upload.running = false;
    upload.statusUrl = upload.urls.detail + '/status';
    var holder = document.createElement('div');
    holder.hidden = true;
    holder.setAttribute('data-upload-follow', '');
    document.body.appendChild(holder);
    if (window.htmx) window.htmx.ajax('GET', upload.statusUrl + '?announce=1', { target: holder, swap: 'innerHTML' });
    render();
  }

  /* A hidden status box that is settled has said its end: it goes. */
  function settled() {
    document.querySelectorAll('[data-upload-follow]').forEach(function (holder) {
      if (holder.querySelector('[data-upload-final]')) holder.remove();
    });
  }

  async function send(upload) {
    var retries = 0;
    while (upload === current && !upload.cancelled) {
      var s = upload.state;
      if (s.status !== 'receiving') { follow(upload); return; }
      var end = Math.min(s.received_bytes + s.chunk_size, s.size_bytes);
      var blob = upload.file.slice(s.received_bytes, end);
      var stall = null;
      var watch = function () {
        clearTimeout(stall);
        stall = setTimeout(function () { if (upload.xhr) upload.xhr.abort(); }, STALL_MS);
      };
      watch();
      var res = await request('PUT', upload.urls.chunk + '?offset=' + s.received_bytes, blob,
        function (loaded) { watch(); upload.inFlight = loaded; render(); });
      clearTimeout(stall);
      upload.inFlight = 0;
      if (upload.cancelled) return;
      if (res.data && res.data.id && (res.status === 200 || res.status === 409)) {
        upload.state = res.data;   // 409: the server expects another offset, resync from it
        retries = 0;
        upload.retries = 0;
        render();
        continue;
      }
      if (res.status === 400 && res.data && res.data.error && !res.data.retry) {
        return fail(res.data.error);
      }
      if (res.status === 403 || res.status === 404) {
        // 404 says why in JSON: the upload was cancelled or purged after 24 h without data.
        return fail((res.data && res.data.error) || 'The server refused the upload (HTTP ' + res.status + ').');
      }
      // Offline, the attempts are not counted: the wait lasts until the network is back.
      if (navigator.onLine !== false) retries += 1;
      if (retries > MAX_RETRIES) {
        upload.retries = 0;
        return fail('Connection lost. Select the same file again: the upload resumes where it stopped.');
      }
      upload.retries = Math.max(retries, 1);
      await waitRetry(upload, 1000 * Math.pow(2, Math.max(retries, 1)));
      if (upload.cancelled) return;
      var state = await request('GET', upload.urls.detail);   // resync, then try again
      if (state.data && state.data.id) upload.state = state.data;
    }
  }

  /* POST the upload, retried like a chunk while the connection is down (no answer at all). */
  async function create(upload, createUrl) {
    var body = JSON.stringify({ filename: upload.file.name, size_bytes: upload.file.size,
                                purpose: upload.purpose });
    var retries = 0;
    for (;;) {
      var res = await request('POST', createUrl, body);
      if (res.status !== 0 || upload.cancelled) { upload.retries = 0; return res; }
      if (navigator.onLine !== false) retries += 1;
      if (retries > MAX_RETRIES) { upload.retries = 0; return res; }
      upload.retries = Math.max(retries, 1);
      await waitRetry(upload, 1000 * Math.pow(2, Math.max(retries, 1)));
      if (upload.cancelled) { upload.retries = 0; return res; }
    }
  }

  async function start(file) {
    if (current && current.running) {
      window.NetStudio.toast('An upload is already running: wait for it or cancel it', 'error');
      return;
    }
    var r = root();
    var createUrl = r.getAttribute('data-create-url');
    current = { file: file, running: true, startedAt: Date.now(), sentAtStart: 0, inFlight: 0,
                purpose: r.getAttribute('data-upload-purpose') || 'archive',
                urls: { list: r.getAttribute('data-list-url') } };
    var upload = current;
    render();
    var res = await create(upload, createUrl);
    if (upload.cancelled) return;
    if (!res.data || !res.data.id) {
      if (res.status === 0) {
        return fail('Cannot reach NetStudio: check the connection, then select the file again.');
      }
      return fail((res.data && res.data.error) || 'The server refused the upload (HTTP ' + res.status + ').');
    }
    upload.state = res.data;
    upload.resumed = res.status === 200 && res.data.received_bytes > 0;
    upload.sentAtStart = res.data.received_bytes;
    upload.urls.detail = createUrl + res.data.id;
    upload.urls.chunk = createUrl + res.data.id + '/chunk';
    // The unfinished upload listed after a reload is the one resuming now: no longer listed.
    document.querySelectorAll('[data-unfinished-upload="' + res.data.id + '"]')
      .forEach(function (el) { el.remove(); });
    document.querySelectorAll('[data-unfinished-uploads]').forEach(function (box) {
      if (!box.querySelector('[data-unfinished-upload]')) box.remove();
    });
    render();
    await send(upload);
  }

  /* Stop the running upload and delete it on the server; forget a finished one. */
  async function cancel() {
    var upload = current;
    if (!upload) return;
    if (!upload.running || !upload.urls.detail) {
      upload.cancelled = true;
      if (upload.xhr) upload.xhr.abort();
      if (upload.wake) upload.wake();
      current = null;
      return;
    }
    upload.cancelled = true;
    upload.running = false;
    if (upload.xhr) upload.xhr.abort();
    if (upload.wake) upload.wake();
    var res = await request('DELETE', upload.urls.detail);
    if (current === upload) current = null;
    window.NetStudio.toast(res.status === 204 ? 'Upload cancelled' : 'The upload could not be cancelled',
      res.status === 204 ? 'success' : 'error');
  }

  document.addEventListener('change', function (e) {
    if (e.target.matches('[data-upload-file]') && e.target.files.length) {
      start(e.target.files[0]);
      e.target.value = '';
    }
  });

  ['dragenter', 'dragover'].forEach(function (type) {
    document.addEventListener(type, function (e) {
      var drop = e.target.closest && e.target.closest('[data-upload-drop]');
      if (!drop) return;
      e.preventDefault();
      drop.classList.add('is-over');
    });
  });

  document.addEventListener('dragleave', function (e) {
    var drop = e.target.closest && e.target.closest('[data-upload-drop]');
    if (drop) drop.classList.remove('is-over');
  });

  document.addEventListener('drop', function (e) {
    var drop = e.target.closest && e.target.closest('[data-upload-drop]');
    if (!drop) return;
    e.preventDefault();
    drop.classList.remove('is-over');
    if (e.dataTransfer.files.length) start(e.dataTransfer.files[0]);
  });

  document.addEventListener('click', function (e) {
    var cancelButton = e.target.closest('[data-upload-cancel]');
    if (cancelButton) {
      e.preventDefault();
      var inModal = cancelButton.closest('.ns-modal');
      cancel().then(function () {
        if (inModal) window.NetStudio.closeModals('upload-modal');
        else if (cancelButton.href) window.location.href = cancelButton.href;
      });
      return;
    }
    if (e.target.closest('[data-upload-background]')) {
      window.NetStudio.closeModals('upload-modal');
      window.NetStudio.toast('Upload continues in the background');
    }
  });

  /* The browser lost or found the network: show it at once, and retry as soon as it is back. */
  window.addEventListener('offline', function () {
    if (!current || !current.running) return;
    if (current.xhr) current.xhr.abort();
    render();
  });
  window.addEventListener('online', function () {
    if (current && current.wake) current.wake();
    render();
  });

  /* The dialog opened again during an upload shows its progress. */
  document.addEventListener('htmx:afterSwap', function () { settled(); render(); });

  window.addEventListener('beforeunload', function (e) {
    if (current && current.running && current.state && current.state.status === 'receiving') {
      e.preventDefault();
      e.returnValue = '';
    }
  });

  /* For the browser checks (agent-browser): the state of the current upload. */
  window.NetStudioUpload = { state: function () { return current && current.state; } };
})();
