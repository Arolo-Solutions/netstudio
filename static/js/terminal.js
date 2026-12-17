/* Web terminal of a lab node.
   JavaScript rather than HTMX: a terminal sends every keystroke and reads an output stream,
   which neither HTMX nor Hyperscript can do. xterm.js draws it (static/libs/, VENDORED.md).

   Each [data-terminal] panel is one session: keystrokes go by POST (batched, one call at a
   time, in order), output comes by long-poll (GET output?after=<seq>), the size by POST
   resize. No WebSocket. Closing the dialog ends the session; "Open in a new tab" moves
   it there instead. Leaving the page sends nothing: a reload (or the next lab page of the tab)
   attaches the dialog again (sessionStorage), and a session no page reads ends 45 s later on
   the server. The server says what to show: the label and badge of each state (in each read),
   and the box of a session that is over (GET ended: why, Reconnect, the pcap of a capture,
   which asks for itself until the pcap is there). */
(function () {
  'use strict';

  /* Most characters of one input call: the server takes 8 KB, a character is 4 bytes at most. */
  var MAX_INPUT_CHARS = 2000;
  /* Milliseconds keystrokes are gathered before a call (an echo comes back in one round trip). */
  var INPUT_DELAY = 8;
  /* Longest wait of an output read, in seconds (the server caps it at 15). */
  var OUTPUT_WAIT = 15;
  /* What the bar says when the server cannot be asked: a read failed (the page reads again),
     or the access to the terminal is gone. Every other state comes from the server. */
  var RECONNECTING = ['Reconnecting', 'badge--amber'];
  var LOST = ['Ended', 'badge--rose'];

  /* Counts the packet lines of a capture (tcpdump -n -l: one line per packet, starting with
     its time, HH:MM:SS.micro) in output that comes in chunks split anywhere. */
  var PACKET_LINE = /^\d{2}:\d{2}:\d{2}\.\d+ /;
  function PacketCounter() {
    this.count = 0;
    this.partial = '';
  }
  PacketCounter.prototype.feed = function (text) {
    var lines = (this.partial + text).split('\n');
    this.partial = lines.pop();
    for (var i = 0; i < lines.length; i++) {
      if (PACKET_LINE.test(lines[i].replace(/^\r+/, ''))) this.count += 1;
    }
    return this.count;
  };

  /* Delay before the next read after `failures` failed reads in a row (ms): 0, then 1, 2, 4,
     8 s, at most 10 s. */
  function retryDelay(failures) {
    if (failures <= 0) return 0;
    return Math.min(10000, 1000 * Math.pow(2, failures - 1));
  }

  /* Bytes of base64 chunks, joined (xterm decodes the UTF-8 itself, across chunks). */
  function decodeChunks(chunks, atobFn) {
    var decode = atobFn || atob;
    var parts = chunks.map(function (chunk) { return decode(chunk); });
    var total = parts.reduce(function (n, p) { return n + p.length; }, 0);
    var bytes = new Uint8Array(total);
    var at = 0;
    parts.forEach(function (text) {
      for (var i = 0; i < text.length; i++) bytes[at++] = text.charCodeAt(i);
    });
    return bytes;
  }

  /* Keystrokes on their way: gathered for INPUT_DELAY ms, sent one call at a time in order,
     MAX_INPUT_CHARS at most per call. `send(text)` returns a promise of the HTTP status.
     429 (the node does not read yet) sends the same text again a little later; 409 (the
     session is over) and 403 / 404 drop everything. */
  function InputQueue(send, timer) {
    this.send = send;
    /* Called as a plain function: setTimeout refuses another `this` in a browser. */
    this.timer = timer || function (fn, delay) { return setTimeout(fn, delay); };
    this.pending = '';
    this.busy = false;
    this.stopped = false;
    this.scheduled = false;
  }
  InputQueue.prototype.push = function (text) {
    if (this.stopped || !text) return;
    this.pending += text;
    this.schedule(INPUT_DELAY);
  };
  InputQueue.prototype.schedule = function (delay) {
    if (this.busy || this.scheduled) return;
    var self = this;
    this.scheduled = true;
    this.timer(function () { self.scheduled = false; self.flush(); }, delay);
  };
  InputQueue.prototype.flush = function () {
    if (this.busy || this.stopped || !this.pending) return Promise.resolve();
    var text = this.pending.slice(0, MAX_INPUT_CHARS);
    /* A surrogate pair is not split between two calls. */
    var last = text.charCodeAt(text.length - 1);
    if (text.length === MAX_INPUT_CHARS && last >= 0xd800 && last <= 0xdbff) text = text.slice(0, -1);
    this.pending = this.pending.slice(text.length);
    this.busy = true;
    var self = this;
    return this.send(text).then(function (status) {
      self.busy = false;
      if (status === 429) {
        self.pending = text + self.pending;
        self.schedule(300);
      } else if (status === 409 || status === 403 || status === 404) {
        self.stop();
      } else if (self.pending) {
        self.schedule(0);
      }
    }, function () {
      self.busy = false;
      self.pending = text + self.pending;
      self.schedule(1000);
    });
  };
  InputQueue.prototype.stop = function () {
    this.stopped = true;
    this.pending = '';
  };

  function csrfToken() {
    try {
      return JSON.parse(document.body.getAttribute('hx-headers') || '{}')['X-CSRFToken'] || '';
    } catch (err) {
      return '';
    }
  }

  function postJSON(url, body) {
    return fetch(url, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() },
      body: JSON.stringify(body || {})
    });
  }

  /* Colours of the terminal, from the tokens of terminals.css (no colour in the code). */
  function themeOf(el) {
    var style = getComputedStyle(el);
    var get = function (name) { return style.getPropertyValue(name).trim(); };
    return {
      background: get('--ns-term-bg'),
      foreground: get('--ns-term-fg'),
      cursor: get('--ns-term-cursor'),
      selectionBackground: get('--ns-term-selection')
    };
  }

  var sessions = [];

  /* sessionStorage key of the dialog session of this tab: its page URL (the token in it is the
     tab's own; sessionStorage is not shared with other tabs or sites). */
  var DIALOG_KEY = 'ns-terminal-dialog';

  function remember(url) {
    try { sessionStorage.setItem(DIALOG_KEY, url); } catch (err) { /* storage disabled */ }
  }

  function forget(url) {
    try {
      if (!url || sessionStorage.getItem(DIALOG_KEY) === url) sessionStorage.removeItem(DIALOG_KEY);
    } catch (err) { /* storage disabled */ }
  }

  /* The dialog of this tab after a reload: GET ?resume=1 answers 204 when the session is over. */
  function resumeDialog() {
    var url;
    try { url = sessionStorage.getItem(DIALOG_KEY); } catch (err) { return; }
    if (!url || !window.htmx || !document.getElementById('modal-container')) return;
    window.htmx.ajax('GET', url + '?resume=1', { target: '#modal-container', swap: 'innerHTML' }).then(function () {
      if (!document.querySelector('#m-terminal [data-terminal]')) forget(url);
    });
  }

  function Session(root) {
    this.root = root;
    this.urls = {
      output: root.dataset.outputUrl,
      input: root.dataset.inputUrl,
      resize: root.dataset.resizeUrl,
      close: root.dataset.closeUrl,
      ended: root.dataset.endedUrl
    };
    this.status = root.dataset.status || 'pending';
    /* A packet capture: read-only, Stop ends it, closing the dialog
       leaves it running (the link panel opens it again). */
    this.capture = root.dataset.capture === '1';
    this.packets = new PacketCounter();
    this.pageUrl = root.dataset.pageUrl;
    if (root.closest('.ns-modal')) remember(this.pageUrl);
    this.seq = 0;
    this.failures = 0;
    this.done = false;
    this.detached = false;
    this.screen = root.querySelector('[data-term-screen]');
    var self = this;
    this.term = new window.Terminal({
      cursorBlink: !this.capture,
      disableStdin: this.capture,
      fontFamily: getComputedStyle(root).getPropertyValue('--mono').trim() || 'monospace',
      fontSize: 13,
      scrollback: 5000,
      theme: themeOf(root)
    });
    this.fit = new window.FitAddon.FitAddon();
    this.term.loadAddon(this.fit);
    this.term.open(this.screen);
    this.input = new InputQueue(function (text) {
      return postJSON(self.urls.input, { data: text }).then(function (r) { return r.status; });
    });
    if (!this.capture) this.term.onData(function (data) { self.input.push(data); });
    this.term.onResize(function (size) { self.sendSize(size.cols, size.rows); });
    this.term.attachCustomKeyEventHandler(function (e) {
      if (e.type !== 'keydown' || !e.ctrlKey || !e.shiftKey) return true;
      if (e.code === 'KeyC') { self.copy(); return false; }
      if (e.code === 'KeyV') { self.paste(); return false; }
      return true;
    });
    /* Escape belongs to the terminal (vi, a CLI): the dialog does not close on it. */
    root.addEventListener('keydown', function (e) { if (e.key === 'Escape') e.stopPropagation(); });
    root.querySelector('[data-term-copy]').addEventListener('click', function () { self.copy(); });
    var paste = root.querySelector('[data-term-paste]');
    if (paste) paste.addEventListener('click', function () { self.paste(); });
    var stop = root.querySelector('[data-term-stop]');
    if (stop) {
      stop.addEventListener('click', function () {
        stop.disabled = true;
        postJSON(self.urls.close, {});
      });
    }
    var popout = root.querySelector('[data-term-popout]');
    if (root.closest('.ns-term-page')) {
      popout.hidden = true;
    } else {
      popout.addEventListener('click', function () { self.detach(); });
    }
    if (window.ResizeObserver) {
      this.observer = new ResizeObserver(function () { self.refit(); });
      this.observer.observe(this.screen);
    }
    this.refit();
    this.term.focus();
    this.read();
  }

  Session.prototype.refit = function () {
    if (this.done) return;
    try { this.fit.fit(); } catch (err) { /* not laid out yet */ }
  };

  Session.prototype.sendSize = function (cols, rows) {
    var self = this;
    clearTimeout(this.sizeTimer);
    this.sizeTimer = setTimeout(function () {
      if (!self.done) postJSON(self.urls.resize, { cols: cols, rows: rows });
    }, 150);
  };

  /* The bar says `label` in a badge of class `badge`. */
  Session.prototype.showState = function (label, badge) {
    var el = this.root.querySelector('[data-term-state]');
    el.textContent = label;
    el.className = badge;
  };

  Session.prototype.copy = function () {
    var text = this.term.getSelection();
    if (text && navigator.clipboard) navigator.clipboard.writeText(text);
    this.term.focus();
  };

  Session.prototype.paste = function () {
    var self = this;
    if (!navigator.clipboard || !navigator.clipboard.readText) return;
    navigator.clipboard.readText().then(function (text) {
      if (text) self.term.paste(text);
      self.term.focus();
    }, function () { /* the browser refused: Ctrl+V / Cmd+V in the terminal still works */ });
  };

  /* Read the output by long-poll until the session ends. */
  Session.prototype.read = function () {
    var self = this;
    if (this.done || this.detached) return;
    if (!this.root.isConnected) { this.end(true); return; }
    var url = this.urls.output + '?after=' + this.seq + '&status=' + encodeURIComponent(this.status) +
      '&wait=' + OUTPUT_WAIT;
    fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' } }).then(function (r) {
      if (r.status === 403 || r.status === 404) {
        self.finish('You no longer have access to this terminal.');
        return null;
      }
      if (!r.ok) throw new Error('status ' + r.status);
      return r.json();
    }).then(function (answer) {
      if (!answer || self.done) return;
      self.failures = 0;
      self.take(answer);
      if (answer.status === 'ended') {
        self.finish();
        return;
      }
      setTimeout(function () { self.read(); }, answer.busy ? 1000 : 0);
    }).catch(function () {
      if (self.done) return;
      self.failures += 1;
      self.showState(RECONNECTING[0], RECONNECTING[1]);
      setTimeout(function () { self.read(); }, retryDelay(self.failures));
    });
  };

  Session.prototype.take = function (answer) {
    if (answer.skipped) this.term.write('\r\n\x1b[2m[earlier output dropped]\x1b[0m\r\n');
    if (answer.chunks && answer.chunks.length) {
      var text = decodeChunks(answer.chunks);
      this.term.write(text);
      if (this.capture) this.showCount(this.packets.feed(text));
    }
    if (typeof answer.seq === 'number') this.seq = answer.seq;
    if (answer.status) {
      this.status = answer.status;
      this.showState(answer.state_label, answer.badge);
    }
    if (answer.host_key_changed) {
      var warning = this.root.querySelector('[data-term-warning]');
      warning.querySelector('[data-term-key]').textContent = answer.host_key || '';
      warning.hidden = false;
      this.refit();
    }
  };

  /* The packet count of a capture, in its bar. */
  Session.prototype.showCount = function (count) {
    var el = this.root.querySelector('[data-term-count]');
    if (el) el.textContent = count + (count === 1 ? ' packet' : ' packets');
  };

  /* The session is over: the terminal stays readable, input stops, and the server draws the
     box (Reconnect; for a capture its count and Download .pcap once NetStudio has the file).
     `lost`: the access is gone, the server will not answer: the box says it. */
  Session.prototype.finish = function (lost) {
    if (this.done) return;
    this.done = true;
    this.input.stop();
    this.term.options.disableStdin = true;
    this.term.options.cursorBlink = false;
    var ended = this.root.querySelector('[data-term-ended]');
    if (this.capture) {
      var stop = this.root.querySelector('[data-term-stop]');
      if (stop) stop.hidden = true;
    }
    if (lost) {
      this.showState(LOST[0], LOST[1]);
      var box = document.createElement('div');
      box.className = 'ns-term__ended-box';
      box.textContent = lost;
      ended.replaceChildren(box);
    } else if (window.htmx) {
      window.htmx.ajax('GET', this.urls.ended, { target: ended, swap: 'innerHTML' });
    }
    ended.hidden = false;
    forget(this.pageUrl);
    this.fit.fit();
    this.term.scrollToBottom();
    if (this.observer) this.observer.disconnect();
  };

  /* End the session on the server: its dialog was closed or replaced. */
  Session.prototype.end = function () {
    if (this.detached) return;
    if (this.capture) {
      /* A capture goes on without its dialog: Stop ends it. */
      this.detached = true;
      this.done = true;
      forget(this.pageUrl);
      if (this.observer) this.observer.disconnect();
      return;
    }
    var wasDone = this.done;
    this.done = true;
    this.input.stop();
    forget(this.pageUrl);
    if (this.observer) this.observer.disconnect();
    if (wasDone && this.status === 'ended') return;
    postJSON(this.urls.close, {});
  };

  /* "Open in a new tab": the session goes on there; this dialog lets it go without ending it. */
  Session.prototype.detach = function () {
    forget(this.pageUrl);
    this.detached = true;
    this.done = true;
    this.input.stop();
    if (this.observer) this.observer.disconnect();
    var modal = this.root.closest('.ns-modal');
    if (modal && window.NetStudio) window.NetStudio.closeModals(modal.id);
  };

  function start(scope) {
    if (!window.Terminal || !window.FitAddon) return;
    var roots = (scope && scope.querySelectorAll) ? scope.querySelectorAll('[data-terminal]') : [];
    if (scope && scope.matches && scope.matches('[data-terminal]')) roots = [scope];
    Array.prototype.forEach.call(roots, function (root) {
      if (root.netstudioTerminal) return;
      root.netstudioTerminal = new Session(root);
      sessions.push(root.netstudioTerminal);
    });
  }

  if (typeof document !== 'undefined' && document.addEventListener) {
    document.addEventListener('DOMContentLoaded', function () {
      start(document);
      resumeDialog();
    });
    /* htmx puts the dialog (and a reconnected panel) in the page. */
    document.addEventListener('htmx:load', function (e) { start(e.target); });
    /* A dialog removed (its cross, another dialog) ends its session. */
    var observer = new MutationObserver(function () {
      sessions = sessions.filter(function (s) {
        if (s.root.isConnected) return true;
        s.end();
        return false;
      });
    });
    document.addEventListener('DOMContentLoaded', function () {
      observer.observe(document.body, { childList: true, subtree: true });
    });
  }

  window.NetStudioTerminal = {
    InputQueue: InputQueue,
    PacketCounter: PacketCounter,
    decodeChunks: decodeChunks,
    retryDelay: retryDelay,
    MAX_INPUT_CHARS: MAX_INPUT_CHARS
  };
})();
