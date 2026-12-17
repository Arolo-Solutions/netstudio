/* The studio editor: palette, drop, link creation, selection, moves, delete, the inspector
   edits, the management network drawing, validation, save, the YAML preview and the start
   from the top bar, on top of NetMap.js. JavaScript rather than HTMX: graph editing cannot be
   expressed with HTMX.

   NetMap draws; the editor decides. It uses only the public NetMap API:
   never `map.view` or a renderer, which the lint of `make lint` refuses. */

import { isExpiredRedirect, sendJSON } from './api.js';
import { Panel, formatBytes } from './panel.js';
import { History } from './history.js';
import { StudioError, groupId, savedIssues, snapPoint } from './model.js';

/* Distance between two nodes added with the + button, in graph units. */
const STEP = 60;

/* Margin kept inside the canvas edges when + looks for a visible spot, in pixels. */
const VIEW_MARGIN = 60;

/* Pause after the last edit before the server validates the topology again. */
const VALIDATE_DELAY_MS = 500;

/* NetMap ids of the management network drawing: not elements of the topology. Node
   and link uids are row ids or `new-<n>`, so they never take these. */
const MGMT = 'mgmt';
const MGMT_LINK = 'mgmt-';
const MGMT_OFFSET_Y = 150;

/* Pause after the last edit before the draft is kept in the browser. */
const DRAFT_DELAY_MS = 400;

/* NetMap status drawing the validation of an element: red with an error, amber with a
   warning (the studio has no live state, every element is `unknown` otherwise). */
const ISSUE_STATUS = { error: 'down', warning: 'degraded' };

function toast(message, status) {
  if (window.NetStudio) window.NetStudio.toast(message, status);
}

function theme() {
  return document.documentElement.getAttribute('data-bs-theme') === 'dark' ? 'dark' : 'light';
}

function isTyping(target) {
  return !!(target && target.closest && target.closest('input, textarea, select, [contenteditable]'));
}

export class Editor {
  constructor(model, config, NetMapClass) {
    this.model = model;
    this.config = config;
    this.locked = !!config.locked;
    /* A deployed lab with write access: the port forwards still change and save. */
    this.forwardsOnly = this.locked && !!config.forwards_editable;
    this.showMgmt = false;
    this.drawnNames = new Map(); // node uid -> name drawn since the load (mapData draws deviceName(node))
    this.validation = 0;
    this.validateTimer = null;
    this.validating = false; // a validation is due or on its way (read by tests/ui/)
    this.drawnStatus = new Map();
    this.selection = { nodes: new Set(), links: new Set(), stacks: new Set() };
    /* The view follows the nodes added (a fit after each) until the user zooms or pans by hand;
       `panning` is a press on the canvas background, which d3 turns into a pan. */
    this.follow = true;
    this.panning = false;
    this.dirty = false;
    this.changes = 0; // edits since the load: a save clears the dirty state only if none came during it
    this.saving = false;
    this.draftKey = `netstudio.studio-draft.${config.lab.id}`;
    this.draftTimer = null;
    this.keepDraft = false; // set by a save refused for an expired session, until the next save
    this.draftNotice = null; // what the draft callout says after a reload, see restoreDraft
    this.draftConflict = false; // the draft kept is the one of a save refused for a conflict
    this.staleDraft = null; // that draft after the reload, until it is put back or discarded
    this.expiryToast = false; // the session-expired toast of bindExpiry was shown, until the next save
    const restored = this.restoreDraft();
    // Undo and redo (history.js): from the topology as it opens, saved unless a draft came back.
    this.history = new History();
    this.history.reset(this.model.snapshot(), { saved: !restored });
    this.el = {
      canvas: document.getElementById('st-canvas'),
      hint: document.getElementById('st-hint'),
      dirty: document.getElementById('st-dirty'),
      save: document.getElementById('st-save'),
      mgmt: document.getElementById('st-mgmt'),
      palette: document.getElementById('st-palette'),
      filter: document.getElementById('st-filter'),
      none: document.getElementById('st-pal-none'),
      props: document.getElementById('st-props'),
      modal: document.getElementById('st-delete'),
      validate: document.getElementById('st-validate'),
      check: document.getElementById('st-check'),
      yaml: document.getElementById('st-yaml'),
      yamlModal: document.getElementById('st-yaml-modal'),
      yamlBody: document.getElementById('st-yaml-body'),
      yamlSub: document.getElementById('st-yaml-sub'),
      yamlCopy: document.getElementById('st-yaml-copy'),
      start: document.getElementById('st-start'),
      draft: document.getElementById('st-draft'),
      apply: document.getElementById('st-apply'),
      undo: document.getElementById('st-undo'),
      redo: document.getElementById('st-redo'),
    };
    this.starting = false;
    this.yamlText = '';
    this.yamlRun = 0;
    this.panel = new Panel(this.el.props, model, config, {
      edited: (change) => this.edited(change),
      select: (nodes, links, stacks) => this.select(nodes, links, stacks),
      toggleStack: (uid) => {
        if (this.model.expanded.has(uid)) this.collapseStack(uid);
        else this.expandStack(uid);
        this.panel.render(this.selection);
      },
      askDelete: () => this.askDelete(),
      confirm: (question) => this.confirm(question),
      pullImage: (reference) => this.pullImage(reference),
      pullReady: async () => {
        await this.validate();
        this.panel.render(this.selection);
      },
      toast,
    });
    this.panel.setIssues(config.validation || {});
    this.map = new NetMapClass({
      container: this.el.canvas,
      theme: theme(),
      layout: 'manual',
      controlsPosition: 'top-right',
      interfaceLabels: 'always',
      autoFit: false, // NetStudioFit fits, with a zoom cap (static/js/mapfit.js)
      draggable: !this.locked,
      contextMenu: { device: (device) => this.deviceMenu(device) },
    });
    this.map.load(model.mapData());
    window.NetStudioFit.install(this.map, this.el.canvas);
    this.bindMap();
    this.bindCanvas();
    this.bindPalette();
    this.bindToolbar();
    this.bindExpiry();
    this.drawIssues();
    this.renderSelection();
    this.updateStart();
    if (restored) {
      this.setDirty(true, null);
      this.scheduleValidate();
    }
    this.showDraftNotice();
  }

  /* ---------- draft kept in the browser ----------

     Only after a save refused for an expired session or a conflict, or an expired session seen
     by a background request (bindExpiry), the unsaved topology is
     kept in the session storage of the tab (then on each edit and on pagehide): the reload goes
     to the login page and back here, and the changes come back once, announced by a callout
     with Discard. Leaving the studio otherwise throws the unsaved changes away, as the
     beforeunload warning says. A draft taken from an older topology version (saved by someone
     since) comes back only after a conflict, when the user chooses to put it back over that
     version; otherwise it is dropped. */

  get canEdit() {
    return this.config.can_write && (!this.locked || this.forwardsOnly);
  }

  /* Links are created only in an editable topology. */
  get canLink() {
    return !!this.config.can_write && !this.locked;
  }

  restoreDraft() {
    if (!this.canEdit) return false;
    let snap = null;
    try {
      snap = JSON.parse(window.sessionStorage.getItem(this.draftKey) || 'null');
    } catch (e) {
      return false;
    }
    if (!snap) return false;
    // Restored once: leaving again without a save drops the changes.
    this.clearDraft();
    if (this.model.restore(snap, { over: !!snap.over })) {
      this.draftNotice = snap.over ? {
        title: 'Your unsaved changes are back over the version saved since',
        text: 'Saving replaces what was saved after you opened the studio. Discard them to keep that version instead.',
      } : {
        title: 'Your unsaved changes were restored',
        text: 'They were kept in this tab when the page reloaded. Save to keep them, or discard them to get the saved topology back.',
      };
      return true;
    }
    if (snap.conflict) {
      // The save was refused because someone saved first: the page shows their version, the
      // user chooses which one stays.
      this.staleDraft = snap;
      this.draftNotice = {
        title: 'Your unsaved changes were kept',
        text: 'Someone saved this lab after you opened the studio: this page shows their version. Put your changes back to replace it when you save (what they changed is lost), or discard yours.',
        apply: 'Put my changes back',
      };
      return false;
    }
    toast('Your unsaved changes were not restored: the lab was saved since you made them.', 'error');
    return false;
  }

  /* The callout over the canvas that says a draft came back, with Discard: a
     restored change is never silent. It goes with the next save. */
  showDraftNotice() {
    const box = this.el.draft;
    if (!box) return;
    const notice = this.draftNotice;
    box.hidden = !notice;
    if (!notice) return;
    document.getElementById('st-draft-title').textContent = notice.title;
    document.getElementById('st-draft-text').textContent = notice.text;
    const apply = document.getElementById('st-draft-apply');
    apply.hidden = !notice.apply;
    apply.textContent = notice.apply || '';
    if (!box.dataset.bound) {
      box.dataset.bound = '1';
      document.getElementById('st-draft-discard').addEventListener('click', () => this.discardDraft());
      apply.addEventListener('click', () => this.putDraftBack());
    }
  }

  /* Put the changes kept after a conflict back over the version now stored: the page loads
     again with them (model.restore `over`). */
  putDraftBack() {
    if (!this.staleDraft) return;
    try {
      window.sessionStorage.setItem(this.draftKey, JSON.stringify({ ...this.staleDraft, over: true }));
    } catch (e) {
      toast('The browser refused to keep the changes: they cannot be put back.', 'error');
      return;
    }
    window.location.reload();
  }

  /* Discard the restored changes: the page loads the saved topology again. Changes kept after
     a conflict were never applied: the callout goes. */
  discardDraft() {
    if (this.staleDraft) {
      this.staleDraft = null;
      this.draftNotice = null;
      this.showDraftNotice();
      return;
    }
    this.clearDraft();
    this.keepDraft = false;
    this.dirty = false; // no "leave the page?" question: the user asked for it
    window.location.reload();
  }

  /* A background htmx request of the page (the Activity poll of base.html, every 10 s) learns
     that the session expired: htmx would go to the login page at once, before the user can
     save, and the unsaved changes would be lost. While there are unsaved changes the studio
     stays and keeps them in this tab, as after a save refused for the same reason: the user
     signs in again in another tab, then saves. Without unsaved changes the page goes
     to the login page as any other page. */
  bindExpiry() {
    document.addEventListener('htmx:beforeOnLoad', (e) => {
      if (!this.dirty || !this.canEdit || !isExpiredRedirect(e.detail && e.detail.xhr)) return;
      e.preventDefault();
      this.keepDraft = true;
      this.draftConflict = false;
      this.writeDraft();
      if (this.expiryToast) return;
      this.expiryToast = true;
      toast('Your session has expired. Sign in again in another tab, then save here:'
        + ' your unsaved changes are kept in this browser tab.', 'error');
    });
  }

  writeDraft() {
    clearTimeout(this.draftTimer);
    if (!this.keepDraft || !this.dirty || !this.canEdit) return;
    try {
      window.sessionStorage.setItem(this.draftKey, JSON.stringify({ ...this.model.snapshot(), conflict: this.draftConflict }));
    } catch (e) {
      // Storage full or refused: the beforeunload warning still protects the changes.
    }
  }

  clearDraft() {
    clearTimeout(this.draftTimer);
    try {
      window.sessionStorage.removeItem(this.draftKey);
    } catch (e) {
      // Nothing kept.
    }
  }

  /* ---------- state ---------- */

  /* The inspector changed the model: redraw what the change shows on the canvas, then let the
     server validate again. */
  edited({ node, link, stack, field }) {
    this.setDirty(true, this.editLabel({ node, link, stack }));
    if (stack && field === 'name') {
      // The members were renamed with their instance. NetMap keeps a group it already has by id,
      // label included: load without groups first, then with them.
      this.map.load({ ...this.model.mapData(), groups: [] });
      this.redraw();
    }
    if (node && ['name', 'label', 'image_reference'].includes(field)) {
      const n = this.model.node(node);
      const name = this.model.deviceName(n, this.showMgmt);
      this.map.updateDevice(node, { name, tooltip: this.model.tooltip(n) });
      this.drawnNames.set(node, name);
    }
    if (link && (field === 'a_interface' || field === 'b_interface')) {
      // NetMap cannot change the end of a link in place: the link is drawn again.
      this.map.removeLink(link);
      this.map.addLink(this.model.netmapLink(this.model.link(link)));
      this.drawnStatus.delete(`l:${link}`);
      this.map.select({ devices: [...this.selection.nodes], links: [...this.selection.links] });
    }
    if (node && field === 'icon') this.map.updateDevice(node, { type: this.model.deviceType(this.model.node(node)) });
    if (node && ['mgmt_on', 'mgmt_mode', 'mgmt_ipv4', 'name'].includes(field)) this.drawMgmt();
    this.scheduleValidate();
  }

  /* What an edit of the inspector changed, for the Undo tooltip and toast. */
  editLabel({ node, link, stack }) {
    if (node) return `edit ${(this.model.node(node) || {}).name || 'node'}`;
    if (link) return 'edit link';
    if (stack) return `edit ${(this.model.instance(stack) || {}).name || 'stack'}`;
    return 'edit lab settings';
  }

  /* `label` names the edit for Undo ("delete r3"); null for a change that is no edit of its
     own (a draft put back, an edit made during a save). */
  setDirty(dirty, label = 'change') {
    if (dirty) this.changes += 1;
    if (dirty && label !== null && this.history) {
      this.history.record(this.model.snapshot(), label);
      this.updateHistory();
    }
    this.dirty = dirty;
    this.el.dirty.hidden = !dirty;
    this.el.save.classList.toggle('st-save--dirty', dirty);
    this.updateSave();
    this.updateStart();
    clearTimeout(this.draftTimer);
    if (dirty && this.keepDraft) this.draftTimer = setTimeout(() => this.writeDraft(), DRAFT_DELAY_MS);
    else if (!dirty) {
      this.keepDraft = false;
      this.expiryToast = false;
      this.draftConflict = false;
      this.clearDraft();
    }
  }

  /* Start is off while an operation runs (the page says so) or while the topology has no node,
     as on the lab page: a lab without node cannot start. */
  updateStart() {
    const start = this.el.start;
    if (!start) return;
    const empty = this.model.nodes.size === 0;
    start.disabled = this.starting || 'busy' in start.dataset || empty;
    if ('busy' in start.dataset) return;
    if (empty) start.title = 'Add nodes first: a lab without node cannot start';
    else start.removeAttribute('title');
  }

  /* Save is off when nothing can be saved: read access, a deployed lab without a forward
     change, a save on its way. */
  updateSave() {
    this.el.save.disabled = this.saving || !this.config.can_write || (this.locked && !(this.forwardsOnly && this.dirty));
  }

  select(nodes = [], links = [], stacks = []) {
    // A member chosen while its instance is drawn collapsed: the instance opens.
    for (const uid of nodes) {
      const instance = this.model.instanceOf(this.model.node(uid));
      if (instance && !this.model.expanded.has(instance.uid)) this.expandStack(instance.uid);
    }
    this.selection = { nodes: new Set(nodes), links: new Set(links), stacks: new Set(stacks) };
    this.renderSelection();
  }

  /* ---------- stack instances ---------- */

  /* Draw the members of an instance (NetMap group expanded), or fold them into one icon. */
  expandStack(uid) {
    this.model.expanded.add(uid);
    this.map.expandGroup(groupId(uid));
  }

  collapseStack(uid) {
    this.model.expanded.delete(uid);
    this.map.collapseGroup(groupId(uid));
  }

  /* On a collapsed instance, the + unfolds it and a click elsewhere selects it (the panel lists
     its members); the toggle of an expanded one folds it. */
  groupClick(group, event) {
    const uid = String(group.id).replace(/^stack-/, '');
    if (!this.model.instance(uid)) return;
    if (!this.map.isGroupCollapsed(group.id)) this.collapseStack(uid);
    else if (event?.target?.closest?.('.netmap-group-expand')) this.expandStack(uid);
    else this.select([], [], [uid]);
  }

  /* A collapsed instance was dragged: its members moved with it (NetMap). */
  groupMoved(group) {
    if (this.locked) {
      this.map.load(this.model.mapData());
      return;
    }
    const uid = String(group.id).replace(/^stack-/, '');
    const at = this.map.getPositions();
    let moved = false;
    for (const node of this.model.membersOf(uid)) {
      const p = at[node.uid];
      if (p && this.model.moveNode(node.uid, Math.round(p.x), Math.round(p.y))) moved = true;
    }
    if (!moved) return;
    this.setDirty(true, `move ${(this.model.instance(uid) || {}).name || 'stack'}`);
    this.drawMgmt();
  }

  /* Drop stack `slug` at a graph point: the instance and its members. */
  addStack(slug, point) {
    if (this.locked) return null;
    let added;
    try {
      added = this.model.addStack(slug, snapPoint(point));
    } catch (e) {
      if (!(e instanceof StudioError)) throw e;
      toast(e.message, 'error');
      return null;
    }
    this.redraw();
    this.setDirty(true, `add ${added.instance.name}`);
    this.scheduleValidate();
    this.select([], [], [added.instance.uid]);
    return added;
  }

  addStackAtCenter(slug) {
    const { point, visible } = this.freeCenter();
    const added = this.addStack(slug, point);
    if (added) this.reframe(visible);
    return added;
  }

  /* Shift, Ctrl or Cmd + click adds an element to the selection or takes it out. */
  toggle(kind, uid) {
    const set = this.selection[kind];
    if (set.has(uid)) set.delete(uid);
    else set.add(uid);
    this.renderSelection();
  }

  renderSelection() {
    const preview = this.map.getLinkPreview();
    if (preview) {
      this.map.select({ devices: [preview.from] });
    } else {
      this.map.select({ devices: [...this.selection.nodes], links: [...this.selection.links] });
    }
    this.panel.render(this.selection);
  }

  hint(text) {
    this.el.hint.textContent = text || '';
    this.el.hint.hidden = !text;
  }

  /* ---------- NetMap events ---------- */

  bindMap() {
    const map = this.map;
    map.on('device:click', ({ device, event }) => this.nodeClick(device.id, event));
    map.on('device:contextmenu:create-link', ({ device }) => this.startLink(device.id));
    map.on('link:click', ({ link, event }) => {
      if (map.getLinkPreview()) return;
      if (link.id.startsWith(MGMT_LINK)) {
        this.select([link.id.slice(MGMT_LINK.length)]);
        return;
      }
      if (event && (event.shiftKey || event.ctrlKey || event.metaKey)) this.toggle('links', link.id);
      else this.select([], [link.id]);
    });
    map.on('canvas:click', () => {
      this.cancelLink();
      this.select();
    });
    map.on('device:dragend', ({ device, x, y }) => this.moved(device.id, x, y));
    map.on('group:click', ({ group, event }) => this.groupClick(group, event));
    map.on('group:dragend', ({ group }) => this.groupMoved(group));
    document.addEventListener('ns:theme', (e) => map.setTheme(e.detail.theme === 'dark' ? 'dark' : 'light'));
    map.on('view:zoom', (e) => this.zoomed(e));
  }

  /* NetMap's view:zoom gives {scale, center: {x, y}}, `center` being the translation of the
     view: kept as the `pan` of the layout sent on save (not read back: the fit wins). */
  zoomed({ scale, center }) {
    // A pan by hand: the view no longer follows the nodes added. A fit or a drag of a
    // node never has the background pressed.
    if (this.panning) this.follow = false;
    // A deployed lab keeps its stored layout: only its forwards may change.
    if (this.locked || !center) return;
    this.model.layout = { zoom: scale, pan: { x: center.x, y: center.y } };
  }

  /* A drag ended: snap to the grid and move the other selected nodes by the same offset. A
     press without a move also ends a drag (NetMap): nothing changes then. */
  moved(uid, x, y) {
    if (this.locked) return;
    const node = this.model.node(uid);
    if (!node) return;
    const to = snapPoint({ x, y });
    const dx = to.x - node.x;
    const dy = to.y - node.y;
    if (to.x !== x || to.y !== y) this.map.updateDevice(uid, { position: to });
    if (!this.model.moveNode(uid, to.x, to.y)) return;
    if (this.selection.nodes.has(uid)) {
      for (const other of this.selection.nodes) {
        if (other === uid) continue;
        const n = this.model.node(other);
        if (!n) continue;
        this.model.moveNode(other, n.x + dx, n.y + dy);
        this.map.updateDevice(other, { position: { x: n.x, y: n.y } });
      }
    }
    this.setDirty(true, this.selection.nodes.size > 1 ? 'move nodes' : `move ${(this.model.node(uid) || {}).name || 'node'}`);
    this.drawMgmt();
    this.panel.render(this.selection);
  }

  /* ---------- management network ---------- */

  /* Draw the whole topology again (a stack instance added or removed: NetMap takes groups at
     load only). The zoom stays; statuses, names and the management network are drawn again. */
  redraw() {
    this.map.load(this.model.mapData());
    this.drawnStatus.clear();
    this.drawnNames.clear();
    this.drawMgmt();
    this.drawIssues();
  }

  /* Draw a node added to the model (new or pasted), named for the current view. */
  drawNode(node) {
    const device = this.model.device(node, this.showMgmt);
    this.map.addDevice(device);
    this.drawnNames.set(node.uid, device.name);
  }

  /* The "Management network" toggle draws it as one device linked to every node on it, and
     adds the node address to the node name (model.deviceName). */
  setMgmt(on) {
    this.showMgmt = on;
    this.el.mgmt.classList.toggle('st-on', on);
    this.el.mgmt.setAttribute('aria-pressed', String(on));
    this.drawMgmt();
    // The device is drawn above the nodes: fit the view when it falls outside, and fit
    // the data topology again when it goes, so no empty band stays where it was.
    const at = on ? this.map.getPositions()[MGMT] : null;
    if (at && !this.visible(at)) {
      this.map.fitToView();
      this.mgmtFitted = true;
    } else if (!on && this.mgmtFitted) {
      this.mgmtFitted = false;
      this.map.fitToView();
    }
  }

  /* True when the graph point `p` is inside the visible canvas. */
  visible(p) {
    const rect = this.el.canvas.getBoundingClientRect();
    const s = this.map.graphToScreen(p);
    return !!s && s.x >= rect.left && s.x <= rect.right && s.y >= rect.top && s.y <= rect.bottom;
  }

  drawMgmt() {
    if (this.map.getPositions()[MGMT]) this.map.removeDevice(MGMT);
    // The address goes in the node name, not on the link: at the node end of the link it sat
    // on the data interface labels, and in its middle on the labels of the nodes the link
    // passes. Labels stay readable.
    for (const n of this.model.nodes.values()) {
      const name = this.model.deviceName(n, this.showMgmt);
      if (this.map.getPositions()[n.uid] && (this.drawnNames.get(n.uid) ?? this.model.deviceName(n)) !== name) {
        this.map.updateDevice(n.uid, { name });
        this.drawnNames.set(n.uid, name);
      }
    }
    const on = [...this.model.nodes.values()].filter((n) => this.model.onMgmt(n));
    if (!this.showMgmt || !on.length) return;
    const nodes = [...this.model.nodes.values()];
    const xs = nodes.map((n) => n.x);
    const ys = nodes.map((n) => n.y);
    const subnet = this.config.mgmt.subnet;
    this.map.addDevice({
      id: MGMT,
      name: subnet ? `mgmt ${subnet}` : 'mgmt',
      type: 'switch',
      status: 'unknown',
      position: { x: (Math.min(...xs) + Math.max(...xs)) / 2, y: Math.min(...ys) - MGMT_OFFSET_Y },
      tooltip: { title: 'Management network', rows: [{ key: 'Subnet', value: subnet || 'allocated at the first start' }] },
    });
    for (const n of on) {
      this.map.addLink({ id: `${MGMT_LINK}${n.uid}`, source: { device: n.uid }, target: { device: MGMT }, dashed: true });
    }
  }

  /* ---------- validation ---------- */

  /* The server validates the topology in memory (POST validate, nothing written) a moment
     after the last edit, so the issues shown on the elements follow the edits. The client
     never decides validity itself. Read access cannot validate: it shows the stored issues. */
  scheduleValidate() {
    if (!this.config.can_write) return;
    this.validating = true;
    clearTimeout(this.validateTimer);
    this.validateTimer = setTimeout(() => this.validate(), VALIDATE_DELAY_MS);
  }

  async validate() {
    clearTimeout(this.validateTimer);
    const run = ++this.validation;
    const answer = await sendJSON('POST', this.config.urls.validate, this.model.toPayload());
    if (run !== this.validation) return; // a later edit or a save answered for it
    this.validating = false;
    if (answer.ok) this.showIssues(answer.data);
    return answer;
  }

  showIssues(issues) {
    this.panel.setIssues(issues);
    this.drawIssues();
    this.panel.render(this.selection, { keepTyped: true });
    if (!this.el.check.hidden) this.renderCheck();
  }

  /* Validate button: the server validates the topology as edited now, then the box
     over the canvas lists the result. Read access shows the issues of the stored topology. */
  async checkNow() {
    this.el.validate.disabled = true;
    const answer = this.config.can_write ? await this.validate() : null;
    this.el.validate.disabled = false;
    if (answer && !answer.ok) toast(`Not validated: ${answer.message}`, 'error');
    this.openCheck();
  }

  openCheck() {
    this.renderCheck();
    this.el.check.hidden = false;
  }

  renderCheck() {
    this.el.check.replaceChildren(...this.panel.checkBox().filter(Boolean));
  }

  /* Each element with an issue drawn red (error) or amber (warning) on the canvas. */
  drawIssues() {
    const worst = new Map();
    for (const [kind, list] of [['warning', this.panel.issues.warnings], ['error', this.panel.issues.errors]]) {
      for (const issue of list) {
        const at = issue.target.indexOf(':');
        if (at < 0) continue;
        const type = issue.target.slice(0, at);
        const item = this.model.findByPayloadId(type, issue.target.slice(at + 1));
        if (item) worst.set(`${type === 'node' ? 'n' : 'l'}:${item.uid}`, kind);
      }
    }
    const draw = (key, uid, update) => {
      const status = ISSUE_STATUS[worst.get(key)] || 'unknown';
      if ((this.drawnStatus.get(key) || 'unknown') === status) return;
      update(uid, { status });
      this.drawnStatus.set(key, status);
    };
    for (const uid of this.model.nodes.keys()) draw(`n:${uid}`, uid, (id, c) => this.map.updateDevice(id, c));
    for (const uid of this.model.links.keys()) draw(`l:${uid}`, uid, (id, c) => this.map.updateLink(id, c));
  }

  /* ---------- links ----------

     No mode, as in the containerlab VS Code extension: Shift + click on a node, or Create
     link in its right-click menu, starts a link (the NetMap preview follows the pointer); a
     click on another node ends it; Esc, a click on the empty canvas or on the source again
     cancels it. Nodes stay draggable all the time. */

  /* A click on a node: ends the link in progress; Shift + click starts a link, unless other
     nodes are already selected (it extends the selection then); Ctrl or Cmd + click adds to
     the selection or takes out of it. */
  nodeClick(uid, event) {
    if (this.map.getLinkPreview()) {
      this.linkClick(uid);
      return;
    }
    if (uid === MGMT) {
      this.select();
      return;
    }
    const shift = !!(event && event.shiftKey);
    const toggle = !!(event && (event.ctrlKey || event.metaKey));
    const others = [...this.selection.nodes].some((n) => n !== uid);
    if (shift && !toggle && !others && this.startLink(uid)) return;
    if (shift || toggle) this.toggle('nodes', uid);
    else this.select([uid]);
  }

  /* The right-click menu of a node (NetMap context menu): Create link, in an editable
     topology only. No menu otherwise. */
  deviceMenu(device) {
    const node = this.model.node(device.id);
    if (!node || !this.canLink || this.model.isMember(node)) return null;
    return [{ type: 'title', label: node.name }, { id: 'create-link', label: 'Create link' }];
  }

  /* Start a link from node `uid`: true when started. */
  startLink(uid) {
    if (!this.canLink || !this.model.node(uid)) return false;
    this.map.stopLinkPreview();
    this.map.startLinkPreview(uid);
    this.el.canvas.classList.add('is-linking');
    this.el.canvas.classList.remove('is-refused');
    this.hint('Click the node at the other end. Esc to cancel.');
    this.renderSelection();
    return true;
  }

  /* Cancel the link in progress: true when there was one. */
  cancelLink() {
    if (!this.map.getLinkPreview()) return false;
    this.map.stopLinkPreview();
    this.el.canvas.classList.remove('is-linking', 'is-refused');
    this.hint('');
    this.renderSelection();
    return true;
  }

  /* A click on a node while a link is in progress: the other end. */
  linkClick(uid) {
    const preview = this.map.getLinkPreview();
    if (!preview) return;
    if (uid === MGMT) {
      toast('The management network is not a node: every node joins it through its management interface.', 'error');
      return;
    }
    if (uid === preview.from) {
      // A second click on the source cancels it, and says why no link was drawn.
      this.cancelLink();
      toast('A node cannot be linked to itself: no link was drawn.');
      return;
    }
    let link;
    try {
      link = this.model.addLink(preview.from, uid);
    } catch (e) {
      if (!(e instanceof StudioError)) throw e;
      toast(e.message, 'error');
      return;
    }
    this.map.stopLinkPreview();
    this.map.addLink(this.model.netmapLink(link));
    this.el.canvas.classList.remove('is-linking', 'is-refused');
    this.hint('');
    this.setDirty(true, 'add link');
    this.scheduleValidate();
    // The inspector shows the new link: no toast, which would stack over it link after link.
    this.select([], [link.uid]);
  }

  /* The preview follows the pointer and snaps on the node under it, red when no link would
     be drawn there: on the source (a click there cancels the link) or with no free interface
     (linkRefusal). Every other rule on a link is the server's, shown once it is drawn. */
  previewTo(clientX, clientY) {
    const preview = this.map.getLinkPreview();
    if (!preview) return;
    const point = { x: clientX, y: clientY };
    const hit = this.map.hitTest(point);
    if (hit && hit.type === 'device') {
      const valid = hit.id !== preview.from && this.model.linkRefusal(preview.from, hit.id) === null;
      this.map.updateLinkPreview(hit.id, { valid });
      this.el.canvas.classList.toggle('is-refused', !valid);
    } else {
      const graph = this.map.screenToGraph(point);
      if (graph) this.map.updateLinkPreview(graph);
      this.el.canvas.classList.remove('is-refused');
    }
  }

  /* ---------- canvas: pointer and drop ---------- */

  bindCanvas() {
    const canvas = this.el.canvas;
    // A zoom by hand (the wheel always zooms the canvas, mapfit.js): the view stops following.
    // In the capture phase: d3 stops the wheel and the press on the drawing.
    canvas.addEventListener('wheel', () => { this.follow = false; }, { capture: true, passive: true });
    canvas.addEventListener('pointerdown', (e) => this.pressed(e), { capture: true });
    const released = () => { this.panning = false; };
    window.addEventListener('pointerup', released);
    window.addEventListener('pointercancel', released);
    canvas.addEventListener('mousemove', (e) => this.previewTo(e.clientX, e.clientY));
    canvas.addEventListener('mouseleave', () => {
      if (this.map.getLinkPreview()) this.map.updateLinkPreview(null);
    });
    canvas.addEventListener('dragover', (e) => {
      const types = e.dataTransfer.types;
      if (this.locked || !(types.includes('application/x-netstudio-template') || types.includes('application/x-netstudio-stack'))) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = 'copy';
      canvas.classList.add('is-drop');
    });
    canvas.addEventListener('dragleave', (e) => {
      if (!canvas.contains(e.relatedTarget)) canvas.classList.remove('is-drop');
    });
    canvas.addEventListener('drop', (e) => {
      canvas.classList.remove('is-drop');
      const slug = e.dataTransfer.getData('application/x-netstudio-template');
      const stack = e.dataTransfer.getData('application/x-netstudio-stack');
      if (this.locked || !(slug || stack)) return;
      e.preventDefault();
      const point = this.map.screenToGraph({ x: e.clientX, y: e.clientY });
      if (!point) return;
      if (stack ? this.addStack(stack, point) : this.addNode(slug, point)) this.reframe();
    });
  }

  /* A press on the canvas: on its background (not a node, which drags, nor a control over
     it), a move of the pointer pans the view. */
  pressed(e) {
    const onDrawing = !!(e.target && e.target.closest && e.target.closest('svg'));
    const hit = onDrawing ? this.map.hitTest({ x: e.clientX, y: e.clientY }) : null;
    this.panning = onDrawing && !(hit && (hit.type === 'device' || hit.type === 'group'));
  }

  /* After nodes are added (drop, +, paste): fit the view, animated, while it follows the nodes
     added, that is until the first zoom or pan by hand; after it, only when the new
     node falls outside the view (`visible` false, the + button). The fit keeps the zoom cap
     of NetStudioFit (mapfit.js). */
  reframe(visible = true) {
    if (this.follow || !visible) this.map.fitToView();
  }

  /* Add a node of template `slug` at a graph point. */
  addNode(slug, point) {
    if (this.locked) return null;
    let node;
    try {
      node = this.model.addNode(slug, snapPoint(point));
    } catch (e) {
      if (!(e instanceof StudioError)) throw e;
      toast(e.message, 'error');
      return null;
    }
    this.drawNode(node);
    this.setDirty(true, `add ${node.name}`);
    this.drawMgmt();
    this.scheduleValidate();
    // The inspector shows the new node: no toast, which would stack over it node after node.
    this.select([node.uid]);
    return node;
  }

  /* Graph point for a node added with +: the middle of the visible canvas, or the free spot
     nearest to it (model.freeSpot: clear of the nodes, their names and the links), so a new
     node never lands on another one. A spot inside the visible part wins; `visible` says if
     the point is in it. */
  freeCenter() {
    const rect = this.el.canvas.getBoundingClientRect();
    const graph = (x, y) => this.map.screenToGraph({ x, y });
    const center = snapPoint(graph(rect.left + rect.width / 2, rect.top + rect.height / 2) || { x: 0, y: 0 });
    const a = graph(rect.left + VIEW_MARGIN, rect.top + VIEW_MARGIN);
    const b = graph(rect.right - VIEW_MARGIN, rect.bottom - VIEW_MARGIN);
    const inView = (p) => !a || !b || (p.x >= a.x && p.x <= b.x && p.y >= a.y && p.y <= b.y);
    return this.model.freeSpot(center, STEP, inView);
  }

  /* The + button of the palette: the node goes to the middle of the visible canvas; when the
     view has no free room left, the view is fitted again to show it. */
  addAtCenter(slug) {
    const { point, visible } = this.freeCenter();
    const node = this.addNode(slug, point);
    if (node) this.reframe(visible);
    return node;
  }

  /* ---------- palette ---------- */

  bindPalette() {
    const palette = this.el.palette;
    palette.addEventListener('dragstart', (e) => {
      const item = e.target.closest('[data-template], [data-stack]');
      if (!item || this.locked) {
        e.preventDefault();
        return;
      }
      if (item.dataset.stack) {
        e.dataTransfer.setData('application/x-netstudio-stack', item.dataset.stack);
        e.dataTransfer.setData('text/plain', item.dataset.stack);
        e.dataTransfer.effectAllowed = 'copy';
        return;
      }
      e.dataTransfer.setData('application/x-netstudio-template', item.dataset.template);
      e.dataTransfer.setData('text/plain', item.dataset.template);
      e.dataTransfer.effectAllowed = 'copy';
    });
    palette.addEventListener('click', (e) => {
      const stack = e.target.closest('[data-add-stack]');
      if (stack && !this.locked) {
        this.addStackAtCenter(stack.dataset.addStack);
        return;
      }
      const button = e.target.closest('[data-add]');
      if (!button || this.locked) return;
      this.addAtCenter(button.dataset.add);
    });
    /* Search: JavaScript rather than Hyperscript because the groups left empty and the
       "no match" line follow the items. */
    this.el.filter.addEventListener('input', () => {
      const words = this.el.filter.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
      let shown = 0;
      palette.querySelectorAll('.st-pal-group').forEach((group) => {
        let inGroup = 0;
        group.querySelectorAll('[data-template], [data-stack]').forEach((item) => {
          const hit = words.every((w) => item.dataset.search.includes(w));
          item.hidden = !hit;
          if (hit) inGroup += 1;
        });
        group.hidden = !inGroup;
        shown += inGroup;
      });
      this.el.none.hidden = shown > 0 || !palette.querySelector('.st-pal-group');
    });
  }

  /* ---------- toolbar, keys, delete, save ---------- */

  bindToolbar() {
    this.el.mgmt.addEventListener('click', () => this.setMgmt(!this.showMgmt));
    this.el.save.addEventListener('click', () => this.save());
    this.el.validate.addEventListener('click', () => this.checkNow());
    this.el.yaml.addEventListener('click', () => this.openYaml());
    this.el.yamlCopy.addEventListener('click', () => this.copyYaml());
    if (this.el.start) this.el.start.addEventListener('click', () => this.start());
    if (this.el.undo) this.el.undo.addEventListener('click', () => this.undo());
    if (this.el.redo) this.el.redo.addEventListener('click', () => this.redo());
    this.updateHistory();
    this.el.check.addEventListener('click', (e) => {
      let item;
      if (e.target.closest('[data-check-close]')) this.el.check.hidden = true;
      else if ((item = e.target.closest('[data-select-node]'))) this.select([item.dataset.selectNode], []);
      else if ((item = e.target.closest('[data-select-link]'))) this.select([], [item.dataset.selectLink]);
      else if ((item = e.target.closest('[data-select-stack]'))) this.select([], [], [item.dataset.selectStack]);
    });
    this.el.yamlModal.addEventListener('click', (e) => {
      if (e.target === this.el.yamlModal || e.target.closest('[data-st-close]')) this.closeYaml();
    });
    this.el.modal.addEventListener('click', (e) => {
      if (e.target === this.el.modal || e.target.closest('[data-st-close]')) this.closeModal();
      if (e.target.closest('#st-del-ok')) {
        const ok = this.confirmed;
        this.closeModal();
        if (ok) ok();
      }
    });
    document.addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') {
        e.preventDefault();
        this.save();
        return;
      }
      if ((e.ctrlKey || e.metaKey) && !e.altKey && !isTyping(e.target) && this.el.modal.hidden && this.el.yamlModal.hidden) {
        const key = e.key.toLowerCase();
        // Undo: Ctrl+Z. Redo: Ctrl+Y or Ctrl+Shift+Z. In a field the browser's own undo stays.
        if (key === 'z' || key === 'y') {
          e.preventDefault();
          if (key === 'z' && !e.shiftKey) this.undo();
          else this.redo();
          return;
        }
        if (key === 'c' && this.copySelection()) {
          e.preventDefault();
          return;
        }
        if (key === 'v' && this.paste()) {
          e.preventDefault();
          return;
        }
      }
      if (e.key === 'Escape') {
        if (!this.el.modal.hidden) this.closeModal();
        else if (!this.el.yamlModal.hidden) this.closeYaml();
        else this.cancelLink();
        return;
      }
      if ((e.key === 'Delete' || e.key === 'Backspace') && !isTyping(e.target) && this.el.modal.hidden && this.el.yamlModal.hidden) {
        e.preventDefault();
        this.askDelete();
      }
    });
    window.addEventListener('pagehide', () => this.writeDraft());
    window.addEventListener('beforeunload', (e) => {
      this.writeDraft();
      if (this.dirty) {
        e.preventDefault();
        e.returnValue = '';
      }
    });
  }

  /* ---------- undo, redo (history.js) ---------- */

  /* Undo and redo change what the canvas may change: the whole topology, or the port forwards
     of a deployed lab. A viewer has no history. */
  canTravel() {
    return !!this.history && this.canEdit;
  }

  undo() {
    if (!this.canTravel()) return false;
    return this.travel(this.history.undo(), 'Undone');
  }

  redo() {
    if (!this.canTravel()) return false;
    return this.travel(this.history.redo(), 'Redone');
  }

  /* Show the state of a history step: the canvas drawn again, the selection kept on what is
     still there, "Unsaved changes" gone when the saved topology is back. */
  travel(step, verb) {
    if (!step) return false;
    if (!this.model.restore(step.state)) {
      // Taken from another topology version: never the case between two saves.
      this.history.reset(this.model.snapshot(), { saved: false });
      this.updateHistory();
      return false;
    }
    this.cancelLink();
    // NetMap keeps a group it already has by id, label included: load without groups first.
    this.map.load({ ...this.model.mapData(), groups: [] });
    this.redraw();
    const still = (set, find) => [...set].filter((uid) => find(uid));
    this.select(
      still(this.selection.nodes, (uid) => this.model.node(uid)),
      still(this.selection.links, (uid) => this.model.link(uid)),
      still(this.selection.stacks, (uid) => this.model.instance(uid)),
    );
    this.setDirty(!this.history.atSaved, null);
    this.scheduleValidate();
    this.updateHistory();
    toast(`${verb}: ${step.label}.`);
    return true;
  }

  /* The Undo and Redo buttons: on when there is a step, the step in their tooltip. */
  updateHistory() {
    const can = this.canTravel();
    const set = (button, on, verb, label, keys) => {
      if (!button) return;
      button.disabled = !(can && on);
      const tip = on ? `${verb}: ${label} (${keys})` : `${verb} (${keys})`;
      button.title = tip;
      button.setAttribute('aria-label', tip);
    };
    if (!this.history) return;
    set(this.el.undo, this.history.canUndo, 'Undo', this.history.undoLabel, 'Ctrl+Z');
    set(this.el.redo, this.history.canRedo, 'Redo', this.history.redoLabel, 'Ctrl+Y');
  }

  /* Ctrl or Cmd + C: copy the selected nodes and the links between them; the paste
     needs an editable topology. */
  copySelection() {
    const all = [...this.selection.nodes];
    const uids = all.filter((uid) => !this.model.isMember(this.model.node(uid)));
    if (all.length && !uids.length) {
      toast('A stack member is copied with its instance only: drop the stack again from the palette.', 'error');
      return true;
    }
    if (!uids.length) return false;
    this.clipboard = this.model.copyNodes(uids);
    const n = this.clipboard.nodes.length;
    toast(`${n} node${n === 1 ? '' : 's'} copied. Ctrl + V pastes ${n === 1 ? 'it' : 'them'}.`);
    return true;
  }

  /* Ctrl or Cmd + V: paste the copy on the free spot nearest to its source, so a paste never
     hides under a node (an earlier paste included). */
  paste() {
    if (!this.clipboard || this.locked) return false;
    let pasted;
    try {
      pasted = this.model.pasteNodes(this.clipboard, STEP);
    } catch (e) {
      if (!(e instanceof StudioError)) throw e;
      toast(e.message, 'error');
      return true;
    }
    for (const node of pasted.nodes) this.drawNode(node);
    for (const link of pasted.links) this.map.addLink(this.model.netmapLink(link));
    this.setDirty(true, pasted.nodes.length === 1 ? `paste ${pasted.nodes[0].name}` : `paste ${pasted.nodes.length} nodes`);
    this.drawMgmt();
    this.scheduleValidate();
    this.select(pasted.nodes.map((n) => n.uid));
    this.reframe();
    return true;
  }

  closeModal() {
    this.el.modal.hidden = true;
    this.confirmed = null;
    this.refocus();
  }

  closeYaml() {
    this.el.yamlModal.hidden = true;
    this.refocus();
  }

  /* The studio's own dialogs give the focus back to what opened them (the shell keeps Tab
     inside them while they are open). */
  rememberOpener() {
    const active = document.activeElement;
    this.opener = active && active !== document.body ? active : null;
  }

  refocus() {
    const opener = this.opener;
    this.opener = null;
    if (opener && document.body.contains(opener) && typeof opener.focus === 'function') opener.focus();
  }

  /* The confirmation dialog: `ok` runs on its red button, nothing on Cancel or Esc. */
  confirm({ title, text, action = 'Delete', ok }) {
    document.getElementById('st-del-title').textContent = title;
    document.getElementById('st-del-sub').textContent = text;
    const button = document.getElementById('st-del-ok');
    button.lastChild.textContent = action;
    this.confirmed = ok;
    this.rememberOpener();
    this.el.modal.hidden = false;
    button.focus();
  }

  /* Links go at once; nodes after a confirmation that names what goes with them: their
     links, their port forwards, and the data of the volumes already created on the host,
     deleted by the save. */
  /* Pull an image the library lacks from the declared registries (administrators): the answer
     says which registry has it, or why none does (an undeclared registry, a wrong tag). A pull
     that started is followed by a box of the server, in place of the Pull button
     (panel.watchPull); once it is in the library the topology is validated again (pullReady). */
  async pullImage(reference) {
    const answer = await sendJSON('POST', this.config.urls.pull_reference, { reference });
    const data = answer.data || {};
    if (!(answer.ok && data.ok)) {
      toast(data.message || answer.message || 'The pull could not be started.', 'error');
      return { ok: false };
    }
    toast(`Pull of ${data.reference} started from ${data.registry}.`);
    this.panel.watchPull(reference, this.config.urls.pull_status.replace('/0/', `/${data.image}/`));
    return { ok: true };
  }

  askDelete() {
    if (this.locked) return;
    if (this.selection.stacks.size) {
      this.askDeleteStacks([...this.selection.stacks]);
      return;
    }
    const members = [...this.selection.nodes].map((uid) => this.model.node(uid)).filter((n) => this.model.isMember(n));
    if (members.length) {
      const instance = this.model.instanceOf(members[0]);
      toast(`${members[0].name} is a member of ${instance ? instance.name : 'a stack'}: delete the whole instance, from its panel.`, 'error');
      return;
    }
    const nodes = [...this.selection.nodes].map((uid) => this.model.node(uid)).filter(Boolean);
    if (!nodes.length) {
      if (this.selection.links.size) this.deleteSelection();
      return;
    }
    const links = new Set();
    for (const n of nodes) for (const l of this.model.linksOf(n.uid)) links.add(l.uid);
    for (const uid of this.selection.links) links.add(uid);
    const forwards = nodes.reduce((sum, n) => sum + (n.forwards || []).filter((f) => !f.removed).length, 0);
    const volumes = nodes.flatMap((n) => (n.volumes || [])
      .filter((v) => v.on_host)
      .map((v) => `${n.name}:${v.name}${v.size_bytes ? ` (${formatBytes(v.size_bytes)})` : ''}`));
    const names = nodes.map((n) => n.name).join(', ');
    const count = (n, one) => `${n} ${one}${n === 1 ? '' : 's'}`;
    const going = [[links.size, 'link'], [forwards, 'port forward']].filter(([n]) => n);
    let text = nodes.length === 1 ? '' : `${names}. `;
    if (going.length) {
      const one = going.length === 1 && going[0][0] === 1;
      text += `${going.map(([n, what]) => count(n, what)).join(' and ')} ${one ? 'goes' : 'go'} too.`;
    }
    if (volumes.length) text += ` The data of the volume${volumes.length === 1 ? '' : 's'} ${volumes.join(', ')} is deleted from ${this.config.host.name} when you save.`;
    text = `${text} The change applies when you save.`.trim();
    this.confirm({
      title: nodes.length === 1 ? `Delete ${names}` : `Delete ${nodes.length} nodes`,
      text,
      ok: () => this.deleteSelection(),
    });
  }

  /* Delete stack instances with all their members, after a confirmation that names the
     data of their volumes, deleted from the host by the save. */
  askDeleteStacks(uids) {
    const instances = uids.map((uid) => this.model.instance(uid)).filter(Boolean);
    if (!instances.length) return;
    const members = instances.flatMap((s) => this.model.membersOf(s.uid));
    const volumes = members.flatMap((n) => (n.volumes || [])
      .filter((v) => v.on_host)
      .map((v) => `${n.name}:${v.name}${v.size_bytes ? ` (${formatBytes(v.size_bytes)})` : ''}`));
    const names = instances.map((s) => s.name).join(', ');
    let text = `Its ${members.length} member${members.length === 1 ? '' : 's'} go${members.length === 1 ? 'es' : ''} too: ${members.map((n) => n.name).join(', ')}.`;
    if (volumes.length) text += ` The data of the volume${volumes.length === 1 ? '' : 's'} ${volumes.join(', ')} is deleted from ${this.config.host.name} when you save.`;
    text += ' The change applies when you save.';
    this.confirm({
      title: `Delete ${names}`,
      text,
      ok: () => {
        for (const s of instances) this.model.removeStack(s.uid);
        this.redraw();
        this.setDirty(true, `delete ${names}`);
        this.scheduleValidate();
        this.select();
        toast('Deleted. The change applies when you save.');
      },
    });
  }

  deleteSelection() {
    if (this.locked) return;
    const names = [...this.selection.nodes].map((uid) => (this.model.node(uid) || {}).name).filter(Boolean);
    const links = [...this.selection.links].filter((uid) => this.model.link(uid)).length;
    const parts = [];
    if (names.length) parts.push(names.length === 1 ? names[0] : `${names.length} nodes`);
    if (links && !names.length) parts.push(links === 1 ? 'link' : `${links} links`);
    else if (links) parts.push(`${links} link${links === 1 ? '' : 's'}`);
    const label = `delete ${parts.join(' and ')}`;
    let count = 0;
    for (const uid of this.selection.links) {
      if (this.model.removeLink(uid)) {
        this.map.removeLink(uid);
        count += 1;
      }
    }
    for (const uid of this.selection.nodes) {
      if (!this.model.node(uid)) continue;
      this.model.removeNode(uid);
      this.map.removeDevice(uid);
      count += 1;
    }
    if (!count) return;
    this.setDirty(true, label);
    this.drawMgmt();
    this.scheduleValidate();
    this.select();
    toast('Deleted. The change applies when you save.');
  }

  /* Resolves to true when the topology is stored (with or without errors). */
  async save() {
    if ((this.locked && !this.forwardsOnly) || this.saving) return false;
    this.saving = true;
    this.updateSave();
    // The canvas stays editable during the PUT: an edit made meanwhile is not in the payload.
    const sent = this.changes;
    const answer = await sendJSON('PUT', this.config.urls.save, this.model.toPayload());
    this.saving = false;
    this.updateSave();
    if (answer.ok) {
      this.validation += 1; // a validation asked before the save answers too late
      clearTimeout(this.validateTimer);
      this.validating = false;
      this.model.applySave(answer.data);
      this.panel.packsSaved();
      this.setDirty(false);
      // A new history: the saved rows now have server ids (history.js).
      if (this.history) {
        this.history.reset(this.model.snapshot(), { saved: this.changes === sent });
        this.updateHistory();
      }
      if (this.changes !== sent) {
        // Edited while the save was on its way: still unsaved, chip and leave-page warning kept.
        this.setDirty(true, null);
        this.scheduleValidate();
      }
      // Apply now is offered only with saved changes waiting, as on the Access tab.
      if (this.el.apply) this.el.apply.hidden = !(answer.data.summary && answer.data.summary.pending_forwards);
      this.draftNotice = null;
      this.showDraftNotice();
      this.showIssues(savedIssues(answer.data));
      const errors = (answer.data.errors || []).length;
      if (errors) {
        toast(`Saved with ${errors} error${errors === 1 ? '' : 's'}: the lab cannot start until they are fixed.`, 'error');
      } else {
        toast('Topology saved');
      }
      return true;
    }
    const data = answer.data || {};
    if (answer.status === 409 && data.code === 'conflict') {
      this.keepDraft = true;
      this.draftConflict = true;
      this.writeDraft();
      toast('Not saved: someone saved this lab since you opened the studio. Reload the page to see their version:'
        + ' your changes are kept in this browser tab, and you can then put them back over it.', 'error');
    } else if (answer.status === 409 && data.code === 'read_only') {
      toast('Not saved: the lab is deployed, its topology is read-only. Reload the page.', 'error');
    } else if (answer.status === 422) {
      this.showIssues(data);
      toast(`Not saved: ${answer.message} The errors are shown on the elements.`, 'error');
    } else if (answer.notJson) {
      this.keepDraft = true;
      this.draftConflict = false;
      this.writeDraft();
      toast('Not saved: your session has expired or your access to this lab changed. Sign in again'
        + ' (in another tab, or reload this page), then save: your changes are kept in this browser tab.', 'error');
    } else {
      toast(`Not saved: ${answer.message}`, 'error');
    }
    return false;
  }

  /* ---------- YAML preview ---------- */

  /* The `.clab.yml` of the topology as edited, unsaved changes included: the server generates
     it from the payload as a save would store it, writing nothing (POST clab-preview). Read
     access cannot send a payload: it shows the stored file. */
  async openYaml() {
    const run = ++this.yamlRun;
    this.yamlText = '';
    this.el.yamlCopy.disabled = true;
    this.el.yamlBody.textContent = 'Generating the file…';
    this.rememberOpener();
    this.el.yamlModal.hidden = false;
    this.el.yamlBody.focus();
    let text = null;
    let message = '';
    if (this.config.can_write) {
      const answer = await sendJSON('POST', this.config.urls.preview, this.model.toPayload());
      if (answer.ok) text = answer.data.yaml;
      else if (answer.status === 422) {
        this.showIssues(answer.data);
        this.openCheck();
        message = 'The topology has errors that block the save, so it has no file yet. Fix the errors listed in the validation.';
      } else message = answer.message;
    } else {
      ({ text, message } = await fetchText(this.config.urls.clab));
    }
    if (run !== this.yamlRun) return;
    let sub = this.config.can_write && this.dirty
      ? 'Generated from the topology as edited, unsaved changes included. Read-only.'
      : 'Generated from the saved topology. Read-only.';
    if (text && text.includes('<new-')) sub += ' A new volume gets its Docker name when you save.';
    this.el.yamlSub.textContent = sub;
    if (text === null) {
      this.el.yamlBody.textContent = `No file: ${message}`;
      return;
    }
    this.yamlText = text;
    this.el.yamlBody.textContent = text;
    this.el.yamlCopy.disabled = false;
  }

  async copyYaml() {
    if (!this.yamlText) return;
    // The shared copy (static/js/ns-utils.js) says "Copied" itself.
    if (!(await globalThis.NS.copy(this.yamlText))) {
      toast('The browser refused the copy: select the text and copy it.', 'error');
    }
  }

  /* ---------- start ---------- */

  /* Start from the studio: save the unsaved changes first, refuse while the topology has
     errors (the validation box lists them) or while an operation runs on the lab (a save that
     deletes stored volumes queues their removal), then open the start dialog of the lab page, whose
     answer goes to the lab page to follow the start. The server checks everything again. */
  async start() {
    if (this.starting || !this.el.start || this.el.start.disabled) return;
    this.starting = true;
    this.el.start.disabled = true;
    try {
      if (this.dirty) {
        if (!(await this.save())) return;
      } else if (this.validating && this.config.can_write) {
        await this.validate();
      }
      // The errors the server counted; none known: let it decide.
      const errors = this.panel.overview ? this.panel.overview.errors : 0;
      if (errors) {
        this.openCheck();
        toast(`Fix ${errors === 1 ? 'the error' : `the ${errors} errors`} before starting: the validation lists them.`, 'error');
        return;
      }
      if (await operationRunning(this.config.urls.state)) {
        // The save may have queued the removal of volumes taken out of the topology:
        // the start would be refused while it runs.
        toast('An operation is in progress on this lab, such as the removal from the host of the volumes'
          + ' you deleted: start the lab once it ends. The lab page shows its progress.', 'error');
        return;
      }
      if (window.htmx) {
        await window.htmx.ajax('GET', this.config.urls.start, { target: '#modal-container', swap: 'innerHTML' });
      } else {
        window.location.assign(this.config.urls.start);
      }
    } finally {
      this.starting = false;
      this.updateStart();
    }
  }
}

/* True when the live state of the lab (map-state.json) says an operation runs on it. Any
   failure answers false: the start dialog and the server check again. */
async function operationRunning(url) {
  if (!url) return false;
  try {
    const response = await fetch(url, { credentials: 'same-origin', redirect: 'manual', headers: { Accept: 'application/json' } });
    if (!response.ok) return false;
    const data = await response.json();
    return !!(data && data.lab && data.lab.busy);
  } catch (e) {
    return false;
  }
}

/* GET `url` as text: {text, message}, text null when the answer is not the file. */
async function fetchText(url) {
  try {
    const response = await fetch(url, { credentials: 'same-origin', redirect: 'manual' });
    if (response.ok && response.type !== 'opaqueredirect') return { text: await response.text(), message: '' };
    return { text: null, message: 'Your session has expired or your access to this lab changed: reload the page.' };
  } catch (e) {
    return { text: null, message: 'The server cannot be reached.' };
  }
}
