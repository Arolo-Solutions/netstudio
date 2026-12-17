/* Lab map: the Map tab of the lab page, drawn with NetMap.js.

   Plain JavaScript because the map is a NetMap canvas: HTMX cannot
   drive it. Everything around it stays server side: the side panels are HTMX fragments loaded
   into #map-side on a click, by the id of the element only (`openPanel`). Not NetMap's `htmx`
   option: it puts the whole serialized element in the query string (a link carries both its
   devices), past gunicorn's request line limit (4094 bytes, a 400 before Django).

   - Loads `map.json` (with `?mgmt=1` when the management network is shown) into NetMap.
   - Polls `map-state.json` at the pace the server gives (2 s during an operation, else 15 s)
     and updates devices and links in place with `updateDevice` / `updateLink`; reloads
     `map.json` only when the topology itself changed (`topology_version`).
   - Export as SVG (mapexport.js: computed styles inlined) or as a Draw.io diagram, full screen,
     management network toggle.
   - Full screen puts the whole page in full screen and pins the map box over it (`is-full`),
     not the map box alone: the dialogs (#modal-container) and the toasts (#notify-container)
     are siblings of the page, and the browser only shows what is inside the full-screen
     element. The box then shows the lab name, its state and an exit button (tab_map.html).
     A browser that refuses full screen keeps the map pinned over the window.
   - The right-click menu of a node lists the actions the server sends with each device
     (`menu`, netmap.node_menu): which ones, enabled or why not, is the server's rule.
   - A poll whose lab `key` differs from the last one sends `lab-state`: the page head
     (live.html), the legend item (map_legend_state.html) and the open side panel draw
     themselves again from the server.
   - Nodes can be dragged to tidy the drawing: the positions
     moved are kept for the browser tab (sessionStorage); "Save layout" (write access) keeps
     them for everyone as the lab's positions, the studio's too; "Reset layout" puts back the
     saved positions. Links follow the nodes (NetMap).

   - The side panel opens on the left edge of the map; the map then moves (NetMap panTo, the
     width the panel covers as inset) by the smallest amount that keeps the element clicked
     in view beside it, and again after a refit of a size change or of full screen.

   - Stack instances are NetMap groups, collapsed into one icon: a click opens the
     instance panel (members, states, tool address); its Expand draws the members, kept for
     the browser tab (sessionStorage); the minus of an expanded group folds it again.

   The Map tab can arrive through an HTMX tab switch, so maps start from `htmx.onLoad`, and a
   map stops polling once its container has left the page. */
(function () {
  'use strict';

  function cssVar(name, fallback) {
    var value = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return value || fallback;
  }

  function theme() {
    return document.documentElement.getAttribute('data-bs-theme') === 'dark' ? 'dark' : 'light';
  }

  /* Status colours as the legend and the badges of the Nodes tab: running green, booting blue
     (a custom NetMap status: Docker health starting or unhealthy; on its way, as the lab
     transitions are), exited red, paused amber (also a node stopped from NetStudio), unknown
     grey. */
  function statusColors() {
    return {
      up: { color: cssVar('--green', '#16a34a') },
      booting: { color: cssVar('--blue', '#2563eb') },
      down: { color: cssVar('--rose', '#e11d48') },
      degraded: { color: cssVar('--amber', '#d97706') },
      maintenance: { color: cssVar('--amber', '#d97706') },
      unknown: { color: cssVar('--muted2', '#9ca3af') }
    };
  }

  /* A failed fetch of the map: ``login`` is the login page when the session is gone. */
  function MapError(url, response) {
    this.message = 'map: ' + url + ' answered ' + response.status;
    this.status = response.status;
    this.login = null;
    if (response.redirected && response.ok) {
      var login = new URL(response.url);
      login.searchParams.set('next', window.location.pathname + window.location.search);
      this.login = login.toString();
    }
  }

  function getJSON(url) {
    return fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' } })
      .then(function (response) {
        var type = response.headers.get('Content-Type') || '';
        /* A lost session redirects to the login page (HTML), a lost access gives 404. */
        if (!response.ok || type.indexOf('application/json') !== 0) {
          throw new MapError(url, response);
        }
        return response.json();
      });
  }

  /* Say why the map stopped: an expired session goes to the login page, a lost access
     or another error gets a toast, so stale states do not pass for live ones. */
  function reportFailure(error) {
    console.error(error);
    if (error instanceof MapError && error.login) {
      window.location.assign(error.login);
      return;
    }
    var message = error instanceof MapError && (error.status === 403 || error.status === 404)
      ? 'The map stopped updating: you no longer have access to this lab.'
      : 'The map stopped updating: NetStudio cannot be reached. Reload the page.';
    if (window.NetStudio) window.NetStudio.toast(message, 'error');
  }

  /* The positions moved on this map in this browser tab ({id: {x, y}}); {} when the browser
     keeps nothing (private mode, storage blocked). */
  function readLayout(key) {
    try {
      var value = JSON.parse(window.sessionStorage.getItem(key) || '{}');
      return value && typeof value === 'object' ? value : {};
    } catch (e) {
      return {};
    }
  }

  function csrfToken() {
    try {
      return JSON.parse(document.body.getAttribute('hx-headers') || '{}')['X-CSRFToken'] || '';
    } catch (e) {
      return '';
    }
  }

  function writeLayout(key, moved) {
    try {
      if (Object.keys(moved).length) window.sessionStorage.setItem(key, JSON.stringify(moved));
      else window.sessionStorage.removeItem(key);
    } catch (e) { /* not kept: the layout lasts until the page changes */ }
  }

  function samePoint(a, b) {
    return !!a && !!b && Math.abs(a.x - b.x) < 0.5 && Math.abs(a.y - b.y) < 0.5;
  }

  function LabMap(container, config) {
    this.container = container;
    this.config = config;
    this.side = container.querySelector('#map-side');
    this.mgmtButton = container.querySelector('[data-map-mgmt]');
    this.showMgmt = false;
    this.labKey = config.key;
    this.version = null;
    this.devices = {};
    this.links = {};
    this.groups = {};
    this.timer = null;
    this.full = false;
    /* Positions of the studio (map.json) and the ones the user moved, by device id. */
    this.original = {};
    this.layoutKey = 'ns-labmap-layout:' + config.mapUrl;
    this.moved = readLayout(this.layoutKey);
    /* Stack instances drawn expanded in this tab ({group id: true}). */
    this.groupsKey = 'ns-labmap-groups:' + config.mapUrl;
    this.expanded = readLayout(this.groupsKey);
    this.resetButton = container.querySelector('[data-map-reset]');
    this.saveButton = container.querySelector('[data-map-save]');
    this.map = new NetMap.NetMap({
      container: container,
      theme: theme(),
      layout: 'manual',
      animated: false,
      controls: true,
      controlsPosition: 'top-right',
      interfaceLabels: 'always', // interface name at each end of a link, as in the studio
      autoFit: false, // NetStudioFit fits, with a zoom cap (mapfit.js)
      draggable: true, // session-only layout, see LabMap.prototype.moved
      status: statusColors(),
      contextMenu: { device: this.deviceMenu.bind(this) }
    });
    window.NetStudioFit.install(this.map, container);
    this.fitHeight();
    this.bind();
    this.load(true, false);
  }

  /* Right-click on a device: its panel, then the actions the server lists for it (`menu` of
     map.json and map-state.json, kept from the last poll): each opens its dialog in the modal
     container, a disabled one says why in its label. NetMap draws the menu. */
  LabMap.prototype.deviceMenu = function (device) {
    var items = [
      { type: 'title', label: device.name },
      { id: 'details', label: 'Details', htmx: { url: this.config.panelUrl + '?device={id}', method: 'GET', target: '#map-side', swap: 'innerHTML' } }
    ];
    var menu = (this.devices[device.id] || {}).menu || [];
    if (menu.length) items.push({ type: 'divider' });
    menu.forEach(function (item) {
      items.push(item.disabled
        ? { id: item.id, label: item.label, disabled: true }
        : { id: item.id, label: item.label, htmx: { url: item.url, method: 'GET', target: '#modal-container', swap: 'innerHTML' } });
    });
    return items;
  };

  /* Make the box fill the window under the page head, whatever the head height (it wraps on
     narrow screens), so that the page does not scroll and the legend stays in view (labs.css
     --lab-map-h). Not in full screen, where the box is the whole screen. */
  LabMap.prototype.fitHeight = function () {
    if (this.full || !this.container.isConnected) return;
    var top = this.container.getBoundingClientRect().top + window.scrollY;
    var height = Math.floor(window.innerHeight - top - window.NetStudioFit.spaceBelow(this.container));
    this.container.style.setProperty('--lab-map-h', height + 'px');
  };

  LabMap.prototype.bind = function () {
    var self = this;
    var pending = false;
    this.onResize = function () {
      if (!self.container.isConnected) {
        window.removeEventListener('resize', self.onResize);
        return;
      }
      if (pending) return;
      pending = true;
      window.requestAnimationFrame(function () { pending = false; self.fitHeight(); });
    };
    window.addEventListener('resize', this.onResize);
    /* A panel opened shows, and the map moves so that its element is not under it; one that
       draws itself again (data-map-refresh) stays as it was. */
    this.side.addEventListener('htmx:afterSwap', function (e) {
      var from = e.detail.requestConfig && e.detail.requestConfig.elt;
      if (from && from.hasAttribute && from.hasAttribute('data-map-refresh')) return;
      self.side.hidden = false;
      self.panTarget = panelTarget(e.detail);
      self.keepInView(true);
    });
    this.map.on('canvas:click', function () { self.side.hidden = true; });
    /* A fit without animation (a size change of the box, full screen on or off) draws the
       whole lab again: the element of the open panel is brought back beside it. An animated
       fit is the user's Fit to view, which shows the whole lab. */
    var fit = this.map.fitToView;
    this.map.fitToView = function (options) {
      var result = fit.call(self.map, options);
      if (options && options.animate === false) self.keepInView(false);
      return result;
    };
    Array.prototype.forEach.call(this.container.querySelectorAll('[data-map-export]'), function (item) {
      item.addEventListener('click', function (e) {
        e.preventDefault();
        var menu = item.closest('details');
        if (menu) menu.open = false;
        if (item.getAttribute('data-map-export') === 'drawio') self.exportDrawio();
        else self.exportSVG();
      });
    });
    this.fullButton = this.container.querySelector('[data-map-fullscreen]');
    this.fullButton.addEventListener('click', function () { self.toggleFull(); });
    /* Escape or the browser's own exit leave full screen: the map leaves its pinned place. */
    this.onFullscreen = function () {
      if (self.full && !document.fullscreenElement) self.setFull(false);
    };
    document.addEventListener('fullscreenchange', this.onFullscreen);
    /* Pinned without the browser's full screen (refused): Escape unpins, unless a dialog is
       open (Escape closes the dialog first, main.js). */
    this.onKey = function (e) {
      if (e.key !== 'Escape' || !self.full || document.fullscreenElement) return;
      if (document.querySelector('#modal-container .ns-modal')) return;
      self.setFull(false);
    };
    document.addEventListener('keydown', this.onKey);
    this.mgmtButton.addEventListener('click', function () { self.toggleMgmt(); });
    if (this.resetButton) this.resetButton.addEventListener('click', function () { self.resetLayout(); });
    if (this.saveButton) this.saveButton.addEventListener('click', function () { self.saveLayout(); });
    this.map.on('device:click', function (e) { if (e.device) self.openPanel('device', e.device.id); });
    this.map.on('link:click', function (e) { if (e.link) self.openPanel('link', e.link.id); });
    this.map.on('group:click', function (e) { self.groupClick(e.group, e.event); });
    this.side.addEventListener('click', function (e) {
      var button = e.target.closest('[data-map-expand]');
      if (button) self.expandGroup(button.getAttribute('data-map-expand'));
      /* A member of the stack panel: its group unfolds on the map while its own panel opens,
         so the panel stays. */
      var member = e.target.closest('[data-map-member-of]');
      if (member) self.expandGroup(member.getAttribute('data-map-member-of'), true);
    });
    /* A click without a move ends a drag too: only a real move is kept. */
    this.map.on('device:dragend', function (e) { self.noteMove(e.device.id, { x: e.x, y: e.y }); });
    this.onTheme = function (e) { self.map.setTheme(e.detail.theme); };
    document.addEventListener('ns:theme', this.onTheme);
    /* An action asked from the map (a restart, an extraction): poll now to show it in progress
       (the open side panel draws itself again on the same event). */
    this.onAction = function () { self.schedule(0.5); };
    document.body.addEventListener('lab-action', this.onAction);
  };

  LabMap.prototype.alive = function () {
    return document.body.contains(this.container);
  };

  LabMap.prototype.stop = function () {
    clearTimeout(this.timer);
    document.removeEventListener('ns:theme', this.onTheme);
    document.removeEventListener('fullscreenchange', this.onFullscreen);
    document.removeEventListener('keydown', this.onKey);
    document.body.removeEventListener('lab-action', this.onAction);
    if (this.full) this.setFull(false);
  };

  /* Full screen on or off. On: the map is pinned at once, then the page asks the browser for
     full screen; off: the browser leaves full screen, whose event unpins the map. */
  LabMap.prototype.toggleFull = function () {
    var root = document.documentElement;
    if (this.full) {
      if (document.fullscreenElement && document.exitFullscreen) document.exitFullscreen();
      else this.setFull(false);
      return;
    }
    this.setFull(true);
    if (root.requestFullscreen && !document.fullscreenElement) {
      var asked = root.requestFullscreen();
      if (asked && asked.catch) asked.catch(function () { /* refused: stays pinned to the window */ });
    }
  };

  /* Pin the map box over the page (labs.css .lab-map.is-full) or put it back; the size change
     refits the drawing (mapfit.js). */
  LabMap.prototype.setFull = function (on) {
    this.full = on;
    this.container.classList.toggle('is-full', on);
    document.body.classList.toggle('lab-map-full', on);
    this.fullButton.setAttribute('aria-pressed', on ? 'true' : 'false');
    if (!on) this.fitHeight();
  };

  /* Draw map.json. `first` then starts the polling; `refit` fits the new drawing (the
     management network toggle), a reload after a topology save keeps the user's zoom. */
  LabMap.prototype.load = function (first, refit) {
    var self = this;
    var url = this.config.mapUrl + (this.showMgmt ? '?mgmt=1' : '');
    return getJSON(url).then(function (data) {
      if (!self.alive()) return;
      self.applyGroups(data);
      self.data = data; // for the Draw.io export
      self.map.load(data);
      self.original = self.map.getPositions();
      self.applyLayout();
      self.version = data.metadata.topology_version;
      self.devices = {};
      self.links = {};
      data.devices.forEach(function (d) {
        self.devices[d.id] = { status: d.status, managementIp: d.managementIp, tooltip: JSON.stringify(d.tooltip), menu: d.menu };
      });
      data.links.forEach(function (l) { self.links[l.id] = l.status; });
      self.groups = {};
      (data.groups || []).forEach(function (g) { self.groups[g.id] = g.status; });
      if (refit || first) self.map.fitToView({ animate: false });
      if (first) self.poll();
    }).catch(function (error) { reportFailure(error); });
  };

  /* Stack instances: those expanded in this tab start expanded; a group gone from the
     topology is forgotten. */
  LabMap.prototype.applyGroups = function (data) {
    var self = this;
    var ids = {};
    (data.groups || []).forEach(function (group) {
      ids[group.id] = true;
      if (self.expanded[group.id]) group.collapsed = false;
    });
    Object.keys(this.expanded).forEach(function (id) { if (!ids[id]) delete self.expanded[id]; });
    writeLayout(this.groupsKey, this.expanded);
  };

  /* True when the click landed on the +/- toggle of the group icon. */
  function onToggle(event) {
    var target = event && event.target;
    return !!(target && target.closest && target.closest('.netmap-group-expand'));
  }

  /* The side panel of a node, a link or a stack instance, asked for by its NetMap id. */
  LabMap.prototype.openPanel = function (kind, id) {
    if (!id || !window.htmx) return;
    window.htmx.ajax('GET', this.config.panelUrl + '?' + kind + '=' + encodeURIComponent(id), { target: '#map-side', swap: 'innerHTML' });
  };

  /* The NetMap id a panel was asked for (`?device=`, `?link=` or `?group=` of its URL): a
     click on the map, the Details of the right-click menu, a member of a stack panel. */
  function panelTarget(detail) {
    var path = (detail.pathInfo && detail.pathInfo.requestPath) || (detail.requestConfig && detail.requestConfig.path) || '';
    var query = path.split('?')[1];
    if (!query) return null;
    var params = new URLSearchParams(query);
    return params.get('device') || params.get('link') || params.get('group') || null;
  }

  /* Width of the map the open side panel covers on its left edge, in px: from the edge of the
     box to the right edge of the panel, as drawn (labs.css .lab-side). 0 when it is closed. */
  LabMap.prototype.sideInset = function () {
    if (this.side.hidden) return 0;
    var box = this.container.getBoundingClientRect();
    var panel = this.side.getBoundingClientRect();
    return panel.width > 0 ? Math.max(0, Math.ceil(panel.right - box.left)) : 0;
  };

  /* Keep the element of the open panel in view beside it (NetMap panTo): the map does not
     move when it is already visible, else it moves by the smallest amount, at the same zoom.
     An id the map does not draw (management network hidden, topology changed) is left. */
  LabMap.prototype.keepInView = function (animate) {
    if (!this.panTarget || this.side.hidden) return;
    var left = this.sideInset();
    if (!left) return;
    try {
      this.map.panTo(this.panTarget, { insets: { left: left }, animate: animate });
    } catch (e) {
      if (!(e instanceof TypeError)) return; // not on the map
      throw e;
    }
  };

  /* On a collapsed instance, the + unfolds it and the logo opens its panel; the minus of an
     expanded one folds it. */
  LabMap.prototype.groupClick = function (group, event) {
    if (!group || !group.id) return;
    if (this.map.isGroupCollapsed(group.id)) {
      if (onToggle(event)) {
        this.expandGroup(group.id);
        return;
      }
      this.openPanel('group', group.id);
      return;
    }
    delete this.expanded[group.id];
    writeLayout(this.groupsKey, this.expanded);
    this.map.collapseGroup(group.id);
  };

  /* keepPanel: the side panel stays open (a member opens its own panel at the same time). */
  LabMap.prototype.expandGroup = function (id, keepPanel) {
    if (!id) return;
    this.expanded[id] = true;
    writeLayout(this.groupsKey, this.expanded);
    if (this.map.isGroupCollapsed(id)) this.map.expandGroup(id);
    if (!keepPanel) this.side.hidden = true;
  };

  LabMap.prototype.schedule = function (seconds) {
    var self = this;
    clearTimeout(this.timer);
    this.timer = setTimeout(function () { self.poll(); }, seconds * 1000);
  };

  LabMap.prototype.poll = function () {
    var self = this;
    if (!this.alive()) { this.stop(); return; }
    if (document.hidden) { this.schedule(2); return; }
    getJSON(this.config.stateUrl).then(function (state) {
      if (!self.alive()) { self.stop(); return; }
      self.applyLab(state.lab);
      if (state.lab.topology_version !== self.version) {
        self.load(false, false);
      } else {
        self.applyDevices(state.devices);
        self.applyLinks(state.links);
        self.applyGroupStatus(state.groups || []);
      }
      self.schedule(state.lab.poll_seconds);
    }).catch(function (error) {
      /* Session or access lost: stop and say so. */
      self.stop();
      reportFailure(error);
    });
  };

  /* Update in place: a status alone recolours one device; new hover rows or a new management
     address go through updateDevice too (NetMap redraws, the zoom stays). */
  LabMap.prototype.applyDevices = function (devices) {
    var self = this;
    devices.forEach(function (d) {
      var known = self.devices[d.id];
      if (!known) return;
      known.menu = d.menu;
      if (known.status !== d.status) {
        self.map.updateDevice(d.id, { status: d.status });
        known.status = d.status;
      }
      var tooltip = JSON.stringify(d.tooltip);
      if (known.tooltip !== tooltip || known.managementIp !== d.managementIp) {
        self.map.updateDevice(d.id, { tooltip: d.tooltip, managementIp: d.managementIp });
        known.tooltip = tooltip;
        known.managementIp = d.managementIp;
      }
    });
  };

  LabMap.prototype.applyLinks = function (links) {
    var self = this;
    links.forEach(function (l) {
      if (!(l.id in self.links) || self.links[l.id] === l.status) return;
      self.map.updateLink(l.id, { status: l.status });
      self.links[l.id] = l.status;
    });
  };

  /* A stack instance: its ring follows the worst status of its members. */
  LabMap.prototype.applyGroupStatus = function (groups) {
    var self = this;
    groups.forEach(function (g) {
      if (!(g.id in self.groups) || self.groups[g.id] === g.status) return;
      self.map.updateGroup(g.id, { status: g.status });
      self.groups[g.id] = g.status;
    });
  };

  /* The lab as a whole: when what the page shows of it changed (a start from another tab, an
     operation that ends, a node ready), the page head, the legend and the side panel ask the
     server for their new drawing (lab-state). */
  LabMap.prototype.applyLab = function (lab) {
    if (lab.key === this.labKey) return;
    this.labKey = lab.key;
    document.body.dispatchEvent(new CustomEvent('lab-state'));
  };

  /* Session layout: put the moved nodes where the user left them, after each drawing of
     map.json (first load, management toggle, topology change). A node gone from the topology
     is forgotten. */
  LabMap.prototype.applyLayout = function () {
    var self = this;
    Object.keys(this.moved).forEach(function (id) {
      var at = self.moved[id];
      if (!(id in self.original)) {
        if (id !== 'mgmt' || self.showMgmt) delete self.moved[id];
        return;
      }
      if (at && isFinite(at.x) && isFinite(at.y)) self.map.updateDevice(id, { position: { x: at.x, y: at.y } });
      else delete self.moved[id];
    });
    this.layoutChanged();
  };

  LabMap.prototype.noteMove = function (id, at) {
    if (!(id in this.original) || !isFinite(at.x) || !isFinite(at.y)) return;
    if (samePoint(at, this.moved[id] || this.original[id])) return;
    if (samePoint(at, this.original[id])) delete this.moved[id];
    else this.moved[id] = { x: Math.round(at.x), y: Math.round(at.y) };
    this.layoutChanged();
  };

  LabMap.prototype.resetLayout = function () {
    var self = this;
    Object.keys(this.moved).forEach(function (id) {
      if (id in self.original) self.map.updateDevice(id, { position: self.original[id] });
    });
    this.moved = {};
    this.layoutChanged();
    this.map.fitToView();
  };

  /* Keep the moved positions for everyone: they become the lab's positions, so this map
     starts from them and the tab keeps nothing of its own. */
  LabMap.prototype.saveLayout = function () {
    var self = this;
    var positions = {};
    Object.keys(this.moved).forEach(function (id) { if (id !== 'mgmt') positions[id] = self.moved[id]; });
    if (!Object.keys(positions).length) return;
    this.saveButton.disabled = true;
    fetch(this.config.layoutUrl, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json', 'X-CSRFToken': csrfToken() },
      body: JSON.stringify({ positions: positions })
    }).then(function (response) {
      return response.json().catch(function () { return {}; }).then(function (body) {
        if (!response.ok) throw new Error(body.error || 'The layout was not saved.');
        Object.keys(positions).forEach(function (id) { self.original[id] = positions[id]; });
        self.moved = {};
        self.layoutChanged();
        if (window.NetStudio) window.NetStudio.toast('Layout saved for everyone');
      });
    }).catch(function (error) {
      self.layoutChanged();
      if (window.NetStudio) window.NetStudio.toast(error.message || 'The layout was not saved.', 'error');
    });
  };

  LabMap.prototype.layoutChanged = function () {
    writeLayout(this.layoutKey, this.moved);
    var none = !Object.keys(this.moved).length;
    if (this.resetButton) this.resetButton.disabled = none;
    if (this.saveButton) this.saveButton.disabled = none;
  };

  LabMap.prototype.toggleMgmt = function () {
    this.showMgmt = !this.showMgmt;
    this.mgmtButton.classList.toggle('lab-on', this.showMgmt);
    this.mgmtButton.setAttribute('aria-pressed', this.showMgmt ? 'true' : 'false');
    this.container.querySelector('[data-map-legend-mgmt]').hidden = !this.showMgmt;
    this.side.hidden = true;
    this.load(false, true);
  };

  /* A standalone file that looks like the screen (mapexport.js). */
  LabMap.prototype.exportSVG = function () {
    var svg = window.NetStudioMapExport.build(this.map, this.container, this.config.name);
    if (svg) this.download(svg, this.config.name + '.svg', 'image/svg+xml');
  };

  /* A Draw.io diagram of the nodes and links, at their positions on the map (mapexport.js). */
  LabMap.prototype.exportDrawio = function () {
    if (!this.data) return;
    var text = window.NetStudioMapExport.drawio(this.data, this.map.getPositions(), this.config.name);
    this.download(text, this.config.name + '.drawio', 'application/vnd.jgraph.mxfile');
  };

  LabMap.prototype.download = function (text, name, type) {
    var link = document.createElement('a');
    link.href = URL.createObjectURL(new Blob([text], { type: type }));
    link.download = name;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(function () { URL.revokeObjectURL(link.href); }, 1000);
    if (window.NetStudio) window.NetStudio.toast(name + ' downloaded');
  };

  function start(root) {
    if (!root.querySelectorAll) return;
    var containers = Array.prototype.slice.call(root.querySelectorAll('[data-lab-map]'));
    if (root.matches('[data-lab-map]')) containers.push(root);
    containers.forEach(function (container) {
      if (container.labMap) return;
      var config = document.getElementById(container.getAttribute('data-lab-map'));
      if (!config || typeof NetMap === 'undefined') return;
      container.labMap = new LabMap(container, JSON.parse(config.textContent));
    });
  }

  htmx.onLoad(start);
})();
