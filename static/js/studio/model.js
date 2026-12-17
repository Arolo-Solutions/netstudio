/* Studio topology model: the lab topology kept in memory while it is edited.

   No DOM and no NetMap here, so it runs under `node --test` (tests/js/). It holds the nodes and
   links in the payload format of the API and turns them into NetMap data. Each element also has
   a `uid`, its NetMap id, which never changes: the payload `id` of a new element is a client id
   (`new-3`) until the save answers with its row id, while the drawing keeps the same uid.

   The model only refuses what it cannot write: a link with no free interface to put it on. A
   field typed in the inspector (CPU, memory, environment, exec, wait-for, delay, advanced,
   MTU, node port) is kept as the text typed and sent as it is: the server reads it and reports
   a text it cannot read on that field, like every rule a user can break (validation on save
   and on demand). */

/* A value the model refuses; `field` names the input it concerns when a form has several
   (`name` or `path` of a volume, `port` or `description` of a port forward). */
export class StudioError extends Error {
  constructor(message, field = null) {
    super(message);
    this.field = field;
  }
}

/* Grid of the canvas: positions snap to it when a node is dropped or moved. */
export const GRID = 10;

export function snap(value) {
  return Math.round(value / GRID) * GRID;
}

export function snapPoint(point) {
  return { x: snap(point.x), y: snap(point.y) };
}

const NODE_FIELDS = new Set([
  'name', 'label', 'icon', 'image_reference', 'cpu', 'memory_mb', 'env', 'exec', 'startup',
  'mgmt_on', 'mgmt_mode', 'mgmt_ipv4',
  // containerlab parameters of the Advanced section.
  'type', 'entrypoint', 'cmd', 'startup_delay', 'stages', 'enforce_startup_config',
  'suppress_startup_config', 'advanced', 'credentials_username', 'credentials_password',
]);

/* "Wait for" (containerlab stages, wait-for only), one entry per line: `node:stage` makes the
   node wait at its `create` stage until `node` reaches `stage`; `<own stage>: node:stage`
   waits at another stage of its own. The server reads the lines (payload.read_wait_for). */
export function formatWaitFor(stages) {
  if (typeof stages === 'string') return stages;
  const lines = [];
  for (const [own, spec] of Object.entries(stages || {})) {
    for (const w of (spec && spec['wait-for']) || []) {
      lines.push(own === 'create' ? `${w.node}:${w.stage}` : `${own}: ${w.node}:${w.stage}`);
    }
  }
  return lines.join('\n');
}

/* The Advanced map (containerlab keys of the allow-list), typed as JSON or YAML: sent as typed,
   read by the server (no YAML parser in the browser). */
export function formatAdvanced(value) {
  if (typeof value === 'string') return value;
  return value && Object.keys(value).length ? JSON.stringify(value, null, 2) : '';
}

/* Content of a file read in the browser: text when it is UTF-8 without NUL, else base64. */
export function fileContent(bytes) {
  const data = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  if (!data.includes(0)) {
    try {
      return { encoding: 'text', content: new TextDecoder('utf-8', { fatal: true }).decode(data) };
    } catch (e) {
      // Not UTF-8: base64 below.
    }
  }
  let binary = '';
  for (const byte of data) binary += String.fromCharCode(byte);
  return { encoding: 'base64', content: btoa(binary) };
}

/* Size in bytes of a payload file. */
export function fileSize(file) {
  if (file.encoding === 'base64') {
    const text = String(file.content || '');
    return Math.floor((text.length * 3) / 4) - (text.endsWith('==') ? 2 : text.endsWith('=') ? 1 : 0);
  }
  return new TextEncoder().encode(String(file.content || '')).length;
}
const LINK_FIELDS = new Set(['a_interface', 'b_interface', 'label', 'mtu']);

/* Node fields kept as the text typed: the server reads them. */
const TEXT_FIELDS = new Set(['cpu', 'env', 'exec', 'startup_delay', 'stages', 'advanced']);

/* Environment variables, `KEY=value` lines: read by the server (payload.read_env), which
   reports a line without `=` or a name set twice on the field. */
export function formatEnv(env) {
  return typeof env === 'string' ? env : Object.entries(env || {}).map(([k, v]) => `${k}=${v}`).join('\n');
}

/* The exec commands of a node, typed one per line: containerlab runs them in order
   once the node is up. The server reads the lines (payload.read_exec). */
export function formatExec(commands) {
  return typeof commands === 'string' ? commands : (commands || []).join('\n');
}

/* Memory typed in GB in the inspector, held in MB by the payload: a number typed is
   converted (the unit is the inspector's display, as `gb()` shows MB in GB), any other text
   is sent as typed and the server reports it on the field. */
export function memoryFromGb(value) {
  const text = String(value ?? '').trim();
  const gb = Number(text.replace(',', '.'));
  return text !== '' && Number.isFinite(gb) ? Math.round(gb * 1024) : text;
}

/* Issues of a save answer with the targets of new elements on their row ids: the server
   validated the payload (`node:new-3`), the model has applied the ids since (`node:41`). The
   field of one volume (`volumes.new-4`) moves the same way. */
export function savedIssues(answer) {
  const ids = answer.ids || {};
  const has = (id) => id !== null && Object.prototype.hasOwnProperty.call(ids, id);
  const move = (list) => (list || []).map((issue) => {
    const out = { ...issue };
    const at = issue.target.indexOf(':');
    const id = at < 0 ? null : issue.target.slice(at + 1);
    if (has(id)) out.target = `${issue.target.slice(0, at)}:${ids[id]}`;
    const dot = (issue.field || '').indexOf('.');
    const sub = dot < 0 ? null : issue.field.slice(dot + 1);
    if (has(sub)) out.field = `${issue.field.slice(0, dot)}.${ids[sub]}`;
    return out;
  });
  return { errors: move(answer.errors), warnings: move(answer.warnings), summary: answer.summary || null };
}

/* Distance from point `p` to the segment from `a` to `b`. */
function distanceToSegment(p, a, b) {
  const dx = b.x - a.x;
  const dy = b.y - a.y;
  const length = dx * dx + dy * dy;
  const t = length ? Math.max(0, Math.min(1, ((p.x - a.x) * dx + (p.y - a.y) * dy) / length)) : 0;
  return Math.hypot(p.x - (a.x + t * dx), p.y - (a.y + t * dy));
}

/* True for an id the browser made (`new-3`, see StudioModel.clientId), not a row id yet. */
function isClientId(id) {
  return typeof id === 'string' && id.startsWith('new-');
}

function clone(value) {
  return JSON.parse(JSON.stringify(value));
}

/* Distance between the members of a stack dropped on the canvas, in graph units. */
export const STACK_STEP = 80;

/* NetMap group id of a stack instance (one group per instance). */
export function groupId(instanceUid) {
  return `stack-${instanceUid}`;
}

/* The tooltip of a link on the canvas: its two ends and their interfaces. NetMap's default
   one has a Status row, empty in the studio, so the card showed a blank line. Functions of
   NetMap's own link, so that a renamed node or a changed interface shows at once. */
const endName = (end, device) => (device && device.name) || end.device;
export const LINK_TOOLTIP = {
  title: (l) => `${endName(l.source, l.sourceDevice)} \u2194 ${endName(l.target, l.targetDevice)}`,
  rows: (l) => [
    { key: endName(l.source, l.sourceDevice), value: l.source.interface },
    { key: endName(l.target, l.targetDevice), value: l.target.interface },
  ],
};

export class StudioModel {
  /* payload: the lab JSON of the page; templates: the studio templates
     (apps.labs.services.studio); namePrefix: {category: prefix} for the generated names;
     stacks: the stacks of the palette and those the lab has instances of. */
  constructor(payload, templates, namePrefix, stacks = []) {
    this.templates = new Map(templates.map((t) => [t.slug, t]));
    this.stackDefs = new Map(stacks.map((s) => [s.slug, s]));
    /* Stack instances by uid (`{uid, id, stack, name}`), and those drawn expanded. */
    this.stacks = new Map();
    this.expanded = new Set();
    this.namePrefix = namePrefix || {};
    this.expectedVersion = payload.expected_version ?? null;
    this.lab = clone(payload.lab || {});
    this.layout = clone(payload.layout || {});
    this.nodes = new Map();
    this.links = new Map();
    this.seq = 0;
    const uidOf = new Map();
    for (const raw of payload.nodes || []) {
      const node = clone(raw);
      node.uid = String(node.id);
      // A rule pending removal stays listed but never goes back in the payload.
      for (const f of node.forwards || []) if (f.status === 'pending_remove') f.removed = true;
      uidOf.set(node.id, node.uid);
      this.nodes.set(node.uid, node);
    }
    for (const raw of payload.links || []) {
      const link = clone(raw);
      link.uid = String(link.id);
      link.a = uidOf.get(link.a_node);
      link.b = uidOf.get(link.b_node);
      this.links.set(link.uid, link);
    }
    for (const raw of payload.stacks || []) {
      const instance = { uid: String(raw.id), id: raw.id, stack: raw.stack, name: raw.name };
      this.stacks.set(instance.uid, instance);
    }
  }

  /* ---------- stack instances ----------

     A stack dropped on the canvas is one instance and one node per member, each a normal
     node of the payload with `stack` (the instance payload id) and `stack_member`. Members
     keep every studio property, but their name follows the instance, and they are deleted,
     copied and linked only with the whole instance (the server refuses anything else). */

  stackDef(slug) {
    return this.stackDefs.get(slug) || null;
  }

  instance(uid) {
    return this.stacks.get(uid) || null;
  }

  /* The instance of a member node, or null for a plain node. */
  instanceOf(node) {
    if (!node || node.stack === null || node.stack === undefined) return null;
    for (const instance of this.stacks.values()) if (String(instance.id) === String(node.stack)) return instance;
    return null;
  }

  isMember(node) {
    return !!node && node.stack !== null && node.stack !== undefined;
  }

  membersOf(instanceUid) {
    const instance = this.instance(instanceUid);
    if (!instance) return [];
    return [...this.nodes.values()].filter((n) => String(n.stack) === String(instance.id));
  }

  /* Node name of a member: `<instance>-<member>`, the instance name for the web member. */
  static memberName(instanceName, key, web) {
    return key === web ? instanceName : `${instanceName}-${key}`;
  }

  /* First free instance name of a stack: collector1, collector2... free for the instance and
     for every member node it names. */
  nextInstanceName(def) {
    const taken = new Set([...this.nodes.values()].map((n) => n.name));
    const instances = new Set([...this.stacks.values()].map((s) => s.name));
    for (let i = 1; ; i += 1) {
      const name = `${def.instance_name}${i}`;
      const names = def.members.map((m) => StudioModel.memberName(name, m.key, def.web));
      if (!instances.has(name) && names.every((n) => !taken.has(n))) return name;
    }
  }

  /* Drop stack `slug` at a graph point: the instance and its members, in a small cluster
     around the point (rows of three), named after the instance, `wait_for` turned into
     `stages`. Returns {instance, nodes}. */
  addStack(slug, point) {
    const def = this.stackDef(slug);
    if (!def || !def.enabled) throw new StudioError(`No stack ${slug} in the palette.`);
    for (const m of def.members) {
      if (!this.template(m.node.template)) throw new StudioError(`Stack ${def.name}: no template ${m.node.template}.`);
    }
    const id = this.clientId();
    const instance = { uid: id, id, stack: def.slug, name: this.nextInstanceName(def) };
    const nameOf = (key) => StudioModel.memberName(instance.name, key, def.web);
    const columns = Math.min(3, def.members.length);
    const nodes = def.members.map((m, index) => {
      const src = m.node;
      const nodeId = this.clientId();
      const waits = (src.wait_for || []).map((key) => ({ node: nameOf(key), stage: 'healthy' }));
      // The defaults of a new node of the member template (`new_node`, server), then the member.
      const t = this.template(src.template);
      const node = {
        ...clone(t ? t.new_node : {}),
        uid: nodeId,
        id: nodeId,
        name: nameOf(m.key),
        template: src.template,
        image_reference: src.image_reference,
        label: '',
        icon: '',
        cpu: src.cpu,
        memory_mb: src.memory_mb,
        env: { ...src.env },
        exec: [...(src.exec || [])],
        entrypoint: src.entrypoint || '',
        cmd: src.cmd || '',
        stages: waits.length ? { create: { 'wait-for': waits } } : {},
        advanced: clone(src.advanced || {}),
        files: (src.files || []).map((f) => ({
          id: this.clientId(), name: f.name, path: f.path, read_only: true, encoding: 'text', content: f.content,
        })),
        startup_choice: 'latest',
        startup_version: null,
        mgmt_on: src.mgmt_on !== false,
        mgmt_mode: 'auto',
        mgmt_ipv4: null,
        x: point.x + ((index % columns) - (columns - 1) / 2) * STACK_STEP,
        y: point.y + Math.floor(index / columns) * STACK_STEP,
        forwards: (src.forwards || []).map((f) => ({
          id: this.clientId(), node_port: f.port, protocol: f.protocol, host_port: null, description: f.description,
        })),
        volumes: (src.volumes || []).map((v) => ({ id: this.clientId(), name: v.name, path: v.path })),
        stack: instance.id,
        stack_member: m.key,
      };
      this.nodes.set(node.uid, node);
      return node;
    });
    this.stacks.set(instance.uid, instance);
    return { instance, nodes };
  }

  /* Rename an instance: its members take the new name (`<instance>-<member>`, the instance name
     for the web member) and the `wait-for` of every node follows. Returns true when it changed.

     The name is not checked here: the server reports an invalid or taken instance name, and a
     member name another node has, on the instance and the nodes (stacks.stack_issues,
     validation duplicate_name). Following the members and the wait-for is the edit itself, kept
     here: the next validation must see the topology as renamed. */
  renameInstance(uid, value) {
    const instance = this.stacks.get(String(uid));
    if (!instance) throw new StudioError('No such instance.');
    const name = String(value || '').trim();
    if (name === instance.name) return false;
    // Without its stack the member names cannot be made: nothing to send.
    const def = this.stackDef(instance.stack);
    if (!def) throw new StudioError(`The stack ${instance.stack} is not in the palette: the instance keeps its name.`);
    const members = this.membersOf(instance.uid);
    const renamed = new Map(members.map((n) => [n.name, StudioModel.memberName(name, n.stack_member, def.web)]));
    for (const node of this.nodes.values()) {
      if (typeof node.stages === 'string') {
        // Wait-for lines typed and not saved yet: the node name before `:stage` follows.
        node.stages = node.stages.split('\n').map((line) => line.replace(/([A-Za-z0-9-]+)(:[a-z-]+\s*)$/,
          (all, name, stage) => (renamed.has(name) ? `${renamed.get(name)}${stage}` : all))).join('\n');
        continue;
      }
      for (const stage of Object.values(node.stages || {})) {
        for (const wait of (stage && stage['wait-for']) || []) {
          if (renamed.has(wait.node)) wait.node = renamed.get(wait.node);
        }
      }
    }
    for (const node of members) node.name = renamed.get(node.name);
    instance.name = name;
    return true;
  }

  /* Remove an instance and its members (and their links, none in a valid topology); returns
     the removed member nodes. */
  removeStack(uid) {
    const members = this.membersOf(uid);
    for (const node of members) this.removeNode(node.uid);
    this.stacks.delete(uid);
    this.expanded.delete(uid);
    return members;
  }

  /* How a node is drawn when it has no icon of its own: its stack member's `netmap_type` and
     `vendor` (sent by the server, netmap.default_type), else its template's. */
  look(node) {
    if (node.stack) {
      const instance = this.stacks.get(String(node.stack));
      const def = instance ? this.stackDef(instance.stack) : null;
      const member = def ? (def.members || []).find((m) => m.key === node.stack_member) : null;
      if (member) return member;
    }
    return this.template(node.template) || { netmap_type: 'unknown', vendor: '' };
  }

  /* NetMap icon of a node: its own icon (inspector "Icon"), else the default of `look`. */
  deviceType(node) {
    return node.icon || this.look(node).netmap_type;
  }

  /* NetMap icon of an instance: the logo of its stack, registered by template-icons.js. */
  groupIcon(instance) {
    const def = this.stackDef(instance.stack);
    return `stack-${def && def.logo ? def.logo : 'arolo'}`;
  }

  /* NetMap groups of the instances: collapsed into one icon unless expanded. */
  groups() {
    return [...this.stacks.values()].map((instance) => ({
      id: groupId(instance.uid),
      name: instance.name,
      devices: this.membersOf(instance.uid).map((n) => n.uid),
      collapsible: true,
      collapsed: !this.expanded.has(instance.uid),
      highlighted: true,
      icon: this.groupIcon(instance),
    })).filter((g) => g.devices.length);
  }

  /* A client id, unique in the payload. */
  clientId() {
    this.seq += 1;
    return `new-${this.seq}`;
  }

  template(slug) {
    return this.templates.get(slug) || null;
  }

  node(uid) {
    return this.nodes.get(uid) || null;
  }

  link(uid) {
    return this.links.get(uid) || null;
  }

  /* Data interfaces of a node: those of its template, as the server names them. */
  interfaces(node) {
    const t = this.template(node.template);
    return t ? t.interfaces.slice() : [];
  }

  usedInterfaces(nodeUid, exceptLinkUid = null) {
    const used = new Set();
    for (const l of this.links.values()) {
      if (l.uid === exceptLinkUid) continue;
      if (l.a === nodeUid) used.add(l.a_interface);
      if (l.b === nodeUid) used.add(l.b_interface);
    }
    return used;
  }

  freeInterfaces(nodeUid, exceptLinkUid = null) {
    const node = this.node(nodeUid);
    if (!node) return [];
    const used = this.usedInterfaces(nodeUid, exceptLinkUid);
    return this.interfaces(node).filter((name) => !used.has(name));
  }

  linksOf(nodeUid) {
    return [...this.links.values()].filter((l) => l.a === nodeUid || l.b === nodeUid);
  }

  /* First free generated name of a category: r1, r2... fw1, app1. */
  nextName(category) {
    const prefix = this.namePrefix[category] || 'n';
    const names = new Set([...this.nodes.values()].map((n) => n.name));
    let i = 1;
    while (names.has(`${prefix}${i}`)) i += 1;
    return `${prefix}${i}`;
  }

  /* Add a node of template `slug` at a graph point, as the server says a new node of it is
     (`new_node` of the template): image, resources, environment, proposed port
     forwards and, for apps, volumes. The name and the ids are made here. */
  addNode(slug, point) {
    const t = this.template(slug);
    if (!t || !t.enabled) throw new StudioError(`No template ${slug} in the palette.`);
    const id = this.clientId();
    const node = {
      ...clone(t.new_node),
      uid: id,
      id,
      name: this.nextName(t.category),
      x: point.x,
      y: point.y,
      forwards: t.new_node.forwards.map((f) => ({ id: this.clientId(), ...f })),
      volumes: t.new_node.volumes.map((v) => ({ id: this.clientId(), ...v })),
    };
    this.nodes.set(node.uid, node);
    return node;
  }

  /* Copy of the nodes `uids` and of the links between them, for a paste. */
  copyNodes(uids) {
    const set = new Set(uids.filter((uid) => this.nodes.has(uid) && !this.isMember(this.node(uid))));
    return {
      nodes: [...set].map((uid) => clone(this.node(uid))),
      links: [...this.links.values()].filter((l) => set.has(l.a) && set.has(l.b)).map((l) => clone(l)),
    };
  }

  /* Shift {dx, dy}, in multiples of `step`, that puts every node of `copy` on a free spot
     (no node closer than a step on both axes, so icons and names do not overlap): one step
     down-right of the source when free, else the
     nearest free shift, ring after ring around the source. */
  pasteShift(copy, step) {
    const taken = [...this.nodes.values()];
    const fits = (dx, dy) => copy.nodes.every((src) => !taken.some(
      (n) => Math.abs(n.x - (src.x + dx)) < step && Math.abs(n.y - (src.y + dy)) < step,
    ));
    for (let ring = 1; ring <= 50; ring += 1) {
      if (fits(ring * step, ring * step)) return { dx: ring * step, dy: ring * step };
      for (let i = -ring; i <= ring; i += 1) {
        for (let j = -ring; j <= ring; j += 1) {
          if (Math.max(Math.abs(i), Math.abs(j)) !== ring) continue;
          if (fits(i * step, j * step)) return { dx: i * step, dy: j * step };
        }
      }
    }
    return { dx: step, dy: step };
  }

  /* True when a node at graph point `p` would overlap nothing: no node closer than `step` on
     both axes (its icon and name), and no link passing closer than half a step. */
  isFreeSpot(p, step) {
    for (const n of this.nodes.values()) {
      if (Math.abs(n.x - p.x) < step && Math.abs(n.y - p.y) < step) return false;
    }
    for (const l of this.links.values()) {
      const a = this.node(l.a);
      const b = this.node(l.b);
      if (a && b && distanceToSegment(p, a, b) < step / 2) return false;
    }
    return true;
  }

  /* The free spot (isFreeSpot) nearest to `center`, on rings of `step` around it, for a node
     added with +: the first one `inView` accepts, else the first free one outside.
     Returns {point, visible}. */
  freeSpot(center, step, inView = () => true, rings = 12) {
    let outside = null;
    for (let ring = 0; ring <= rings; ring += 1) {
      for (let dx = -ring; dx <= ring; dx += 1) {
        for (let dy = -ring; dy <= ring; dy += 1) {
          if (Math.max(Math.abs(dx), Math.abs(dy)) !== ring) continue;
          const p = { x: center.x + dx * step, y: center.y + dy * step };
          if (!this.isFreeSpot(p, step)) continue;
          if (inView(p)) return { point: p, visible: true };
          outside = outside || p;
        }
      }
    }
    const point = outside || center;
    return { point, visible: inView(point) };
  }

  /* Paste a copy (copyNodes) on the first free spot next to its source (pasteShift, `step`
     graph units): new nodes with the next free names, their settings, forwards (host port
     allocated on save) and volumes, and the links between them. A copy never takes the fixed
     address or the saved configuration of its source: they belong to that node. Returns
     {nodes, links}. */
  pasteNodes(copy, step) {
    const uids = new Map();
    const nodes = [];
    for (const src of copy.nodes) {
      const t = this.template(src.template);
      if (!t || !t.enabled) throw new StudioError(`No template ${src.template} in the palette.`);
    }
    const { dx, dy } = this.pasteShift(copy, step);
    for (const src of copy.nodes) {
      const t = this.template(src.template);
      const id = this.clientId();
      const { runtime_state, ...fields } = clone(src);
      const node = {
        ...fields,
        uid: id,
        id,
        name: this.nextName(t.category),
        x: src.x + dx,
        y: src.y + dy,
        startup_choice: src.startup_choice === 'version' ? 'latest' : src.startup_choice,
        startup_version: null,
        mgmt_mode: 'auto',
        mgmt_ipv4: null,
        forwards: (src.forwards || []).filter((f) => !f.removed).map((f) => ({
          id: this.clientId(), node_port: f.node_port, protocol: f.protocol, host_port: null, description: f.description,
          web: f.web, // the web app of the lab gateway (issue #4); undefined: inherited on save
        })),
        volumes: (src.volumes || []).map((v) => ({ id: this.clientId(), name: v.name, path: v.path })),
        files: (src.files || []).map((f) => ({ ...f, id: this.clientId() })),
        // The license text never comes to the browser: a copy uses the template license.
        license: null,
      };
      this.nodes.set(node.uid, node);
      uids.set(src.uid, node.uid);
      nodes.push(node);
    }
    const links = copy.links.map((l) => {
      const id = this.clientId();
      const link = {
        uid: id, id, a: uids.get(l.a), b: uids.get(l.b),
        a_interface: l.a_interface, b_interface: l.b_interface, label: l.label, mtu: l.mtu,
      };
      this.links.set(link.uid, link);
      return link;
    });
    return { nodes, links };
  }

  /* Why a link between two nodes cannot be drawn, or null when it can: only what the
     drawing needs, a free interface on each side to put the link on. A self link or a link to
     a stack member is drawn and reported by the server (validation self_link,
     stacks stack_member_link). */
  linkRefusal(aUid, bUid) {
    const a = this.node(aUid);
    const b = this.node(bUid);
    if (!a || !b) return 'Pick two nodes of the lab.';
    for (const n of [a, b]) {
      if (!this.freeInterfaces(n.uid).length) return `No free interface left on ${n.name}.`;
    }
    return null;
  }

  /* Link two nodes on the next free interface of each side. */
  addLink(aUid, bUid) {
    const refusal = this.linkRefusal(aUid, bUid);
    if (refusal) throw new StudioError(refusal);
    const id = this.clientId();
    const link = {
      uid: id,
      id,
      a: aUid,
      b: bUid,
      a_interface: this.freeInterfaces(aUid)[0],
      b_interface: this.freeInterfaces(bUid)[0],
      label: '',
      mtu: null,
    };
    this.links.set(link.uid, link);
    return link;
  }

  /* ---------- inspector edits ----------

     The inspector writes the fields of the payload as the user types them. A field typed as
     text is kept as typed: the server reads it, and reports on the field a text it cannot
     read, as every rule a user can break. */

  /* Set one field of a node; true when the value changed. */
  setNodeField(uid, field, value) {
    const node = this.node(uid);
    if (!node || !NODE_FIELDS.has(field)) throw new StudioError(`No node field ${field}.`);
    if (field === 'memory_mb') value = memoryFromGb(value);
    if (TEXT_FIELDS.has(field)) value = String(value ?? '');
    if (field === 'mgmt_ipv4') value = String(value || '').trim() || null;
    if (field === 'name' || field === 'image_reference') value = String(value).trim();
    if (field === 'startup') return this.setStartup(node, value);
    if (field === 'credentials_username' || field === 'credentials_password') {
      const key = field.slice('credentials_'.length);
      const credentials = { username: '', password: '', ...(node.credentials || {}) };
      const text = key === 'username' ? String(value || '').trim() : String(value || '');
      if (credentials[key] === text) return false;
      node.credentials = { ...credentials, [key]: text };
      return true;
    }
    if (field === 'type' || field === 'entrypoint' || field === 'cmd' || field === 'icon') value = String(value || '').trim();
    if (field === 'enforce_startup_config' || field === 'suppress_startup_config') value = !!value;
    if (JSON.stringify(node[field]) === JSON.stringify(value)) return false;
    node[field] = value;
    // An automatic address off the management network is dropped by the save (save.py
    // mgmt_ipv4) and read back by applyStored; it is not drawn meanwhile (onMgmt).
    return true;
  }

  /* "Boots with": `latest`, `template` or `version:<config id>`. */
  setStartup(node, value) {
    let choice = value;
    let version = null;
    if (String(value).startsWith('version:')) {
      choice = 'version';
      version = Number(String(value).slice(8));
    }
    if (node.startup_choice === choice && node.startup_version === version) return false;
    node.startup_choice = choice;
    node.startup_version = version;
    return true;
  }

  /* Set an interface (`a_interface`, `b_interface`) or an option (`label`, `mtu`) of a link. */
  setLinkField(uid, field, value) {
    const link = this.link(uid);
    if (!link || !LINK_FIELDS.has(field)) throw new StudioError(`No link field ${field}.`);
    // Sent as typed: the server reads it (blank: the default MTU).
    if (field === 'mtu') value = String(value ?? '');
    if (link[field] === value) return false;
    link[field] = value;
    return true;
  }

  setLabField(field, value) {
    if (field !== 'mgmt_outbound') throw new StudioError(`No lab field ${field}.`);
    if (this.lab[field] === value) return false;
    this.lab[field] = value;
    return true;
  }

  /* Add a port forward; `pending` on a deployed lab. Host port null:
     allocated by the server on save. The rule is added as typed: a port that is not a whole
     number, out of 1-65535 or already forwarded, or a name too long, is reported by the server
     on the row of the rule (`forwards.<id>`). */
  addForward(uid, { node_port, protocol, description }, pending = false) {
    const node = this.node(uid);
    if (!node) throw new StudioError('No such node.');
    const port = typeof node_port === 'number' ? node_port : String(node_port ?? '').trim();
    const proto = protocol === 'udp' ? 'udp' : 'tcp';
    const name = String(description || '').trim();
    const forward = {
      id: this.clientId(),
      node_port: port,
      protocol: proto,
      host_port: null,
      description: name,
    };
    if (pending) forward.status = 'pending_add';
    node.forwards.push(forward);
    return forward;
  }

  /* Remove a port forward. On a deployed lab a deployed rule stays listed as pending removal
     (it works until the redeploy) and leaves the payload: the server marks it. */
  removeForward(uid, forwardId, pending = false) {
    const node = this.node(uid);
    const forward = node && node.forwards.find((f) => String(f.id) === String(forwardId));
    if (!forward) return false;
    if (pending && (forward.status === 'deployed' || forward.status === 'pending_remove')) {
      if (forward.removed) return false;
      // Removed since the last save: ticking the service again takes the removal back.
      forward.restorable = forward.status === 'deployed';
      forward.removed = true;
      forward.status = 'pending_remove';
      return true;
    }
    node.forwards = node.forwards.filter((f) => f !== forward);
    return true;
  }

  /* Take back a removal made since the last save (removeForward on a deployed lab): the rule is
     deployed again and goes back in the payload. False when there is nothing to take back. */
  restoreForward(uid, forwardId) {
    const node = this.node(uid);
    const forward = node && node.forwards.find((f) => String(f.id) === String(forwardId));
    if (!forward || !forward.restorable) return false;
    forward.removed = false;
    forward.status = 'deployed';
    forward.restorable = false;
    return true;
  }

  /* Add a volume to an app; created empty at the next start. Its name and mount path
     are the server's to check: it reports them on the row of the volume (`volumes.<id>`). */
  addVolume(uid, { name, path }) {
    const node = this.node(uid);
    if (!node) throw new StudioError('No such node.');
    const volume = { id: this.clientId(), name: String(name || '').trim(), path: String(path || '').trim() };
    node.volumes.push(volume);
    return volume;
  }

  /* Remove a volume; returns it (its data goes when the topology is saved). */
  removeVolume(uid, volumeId) {
    const node = this.node(uid);
    const volume = node && node.volumes.find((v) => String(v.id) === String(volumeId));
    if (!volume) return null;
    node.volumes = node.volumes.filter((v) => v !== volume);
    return volume;
  }

  /* The license file of a node: its text goes to the server once, on save,
     and never comes back (the payload then holds its file name only). An empty or too large
     file is reported by the server on the field `license`. */
  setLicense(uid, { filename, content }) {
    const node = this.node(uid);
    if (!node) throw new StudioError('No such node.');
    node.license = { filename: String(filename || 'license'), content: String(content) };
    return true;
  }

  removeLicense(uid) {
    const node = this.node(uid);
    if (!node || !node.license) return false;
    node.license = null;
    return true;
  }

  /* Add a file to a node: written in the lab folder at start and bound at
     `path` in the container, read-only by default. Its name, path and size are the server's to
     check: it reports them on the row of the file (`files.<id>`). */
  addFile(uid, { name, path, read_only = true, encoding = 'text', content = '' }) {
    const node = this.node(uid);
    if (!node) throw new StudioError('No such node.');
    const file = {
      id: this.clientId(), name: String(name || '').trim(), path: String(path || '').trim(),
      read_only: read_only !== false, encoding, content,
    };
    node.files = [...(node.files || []), file];
    return file;
  }

  /* Set `content` (text files), `read_only`, `name` or `path` of a node file. */
  setFileField(uid, fileId, field, value) {
    const node = this.node(uid);
    const file = node && (node.files || []).find((f) => String(f.id) === String(fileId));
    if (!file || !['content', 'read_only', 'name', 'path'].includes(field)) throw new StudioError('No such file.');
    if (field === 'read_only') value = !!value;
    if (field === 'name' || field === 'path') value = String(value || '').trim();
    if (file[field] === value) return false;
    file[field] = value;
    return true;
  }

  removeFile(uid, fileId) {
    const node = this.node(uid);
    const file = node && (node.files || []).find((f) => String(f.id) === String(fileId));
    if (!file) return null;
    node.files = node.files.filter((f) => f !== file);
    return file;
  }

  /* Node on the management network: always when its template says so (`mgmt_always`,
     routers and firewalls), else unless switched off. */
  onMgmt(node) {
    const t = this.template(node.template);
    return !t || t.mgmt_always || node.mgmt_on !== false;
  }

  /* The element with payload id `id` (a row id or a client id), for the validation targets
     (`node:41`, `link:new-3`): its uid differs once a new element is saved. */
  findByPayloadId(kind, id) {
    const items = kind === 'node' ? this.nodes : kind === 'link' ? this.links : kind === 'stack' ? this.stacks : null;
    if (!items) return null;
    for (const item of items.values()) if (String(item.id) === String(id)) return item;
    return null;
  }

  /* Move a node; true when its position changed. */
  moveNode(uid, x, y) {
    const node = this.node(uid);
    if (!node || (node.x === x && node.y === y)) return false;
    node.x = x;
    node.y = y;
    return true;
  }

  /* Remove a node and its links; returns the removed links. */
  removeNode(uid) {
    const links = this.linksOf(uid);
    for (const l of links) this.links.delete(l.uid);
    this.nodes.delete(uid);
    return links;
  }

  removeLink(uid) {
    return this.links.delete(uid);
  }

  /* Name drawn on the canvas: the node name, and its label after a dot. With the
     management network view on (`mgmt`), the management address of the node follows, so it
     reads next to the node and never sits on a link among the data interface labels. */
  deviceName(node, mgmt = false) {
    const parts = [node.name];
    if (node.label) parts.push(node.label);
    if (mgmt && node.mgmt_ipv4 && this.onMgmt(node)) parts.push(node.mgmt_ipv4);
    return parts.join(' · ');
  }

  /* NetMap device of a node (same drawing as the lab map, labs.services.netmap). The status
     only colours the validation mark (editor.js): the hover rows are the node's own, with no
     runtime state, which a topology being edited does not have. */
  device(node, mgmt = false) {
    const t = this.template(node.template);
    return {
      id: node.uid,
      name: this.deviceName(node, mgmt),
      type: this.deviceType(node),
      status: 'unknown',
      position: { x: node.x, y: node.y },
      vendor: this.look(node).vendor || '',
      model: t ? t.name : node.template,
      tooltip: this.tooltip(node),
    };
  }

  /* Hover rows of a node in the studio: template and image, no status. */
  tooltip(node) {
    const t = this.template(node.template);
    return {
      title: node.name,
      rows: [
        { key: 'Template', value: t ? t.name : node.template },
        { key: 'Image', value: node.image_reference },
      ],
    };
  }

  netmapLink(link) {
    return {
      id: link.uid,
      source: { device: link.a, interface: link.a_interface },
      target: { device: link.b, interface: link.b_interface },
      tooltip: LINK_TOOLTIP,
    };
  }

  mapData() {
    return {
      devices: [...this.nodes.values()].map((n) => this.device(n)),
      links: [...this.links.values()].map((l) => this.netmapLink(l)),
      groups: this.groups(),
    };
  }

  /* The body of PUT /labs/<id>/topology. Read-only fields go back too: the server
     ignores them. */
  toPayload() {
    const nodes = [...this.nodes.values()].map((n) => {
      const { uid, runtime_state, ...rest } = n;
      const out = clone(rest);
      out.forwards = (out.forwards || []).filter((f) => !f.removed).map(({ removed, ...f }) => f);
      return out;
    });
    const links = [...this.links.values()].map((l) => ({
      id: l.id,
      a_node: this.node(l.a).id,
      a_interface: l.a_interface,
      b_node: this.node(l.b).id,
      b_interface: l.b_interface,
      label: l.label,
      mtu: l.mtu,
    }));
    return {
      expected_version: this.expectedVersion,
      lab: {
        mgmt_outbound: this.lab.mgmt_outbound !== false,
        update_images_at_start: !!this.lab.update_images_at_start,
      },
      nodes,
      links,
      layout: clone(this.layout),
      stacks: [...this.stacks.values()].map((s) => ({ id: s.id, stack: s.stack, name: s.name })),
    };
  }

  /* Apply the answer of a save: new topology version, client ids replaced by row ids. */
  applySave(answer) {
    const ids = answer.ids || {};
    const rowId = (id) => (Object.prototype.hasOwnProperty.call(ids, id) ? ids[id] : id);
    for (const n of this.nodes.values()) {
      n.id = rowId(n.id);
      for (const f of n.forwards || []) f.id = rowId(f.id);
      for (const v of n.volumes || []) v.id = rowId(v.id);
      for (const f of n.files || []) f.id = rowId(f.id);
    }
    for (const l of this.links.values()) l.id = rowId(l.id);
    for (const s of this.stacks.values()) s.id = rowId(s.id);
    for (const n of this.nodes.values()) if (this.isMember(n)) n.stack = rowId(n.stack);
    this.expectedVersion = answer.topology_version;
    if (answer.topology) this.applyStored(answer.topology);
  }

  /* Take the read-only fields of the stored topology: host ports allocated, forward
     and volume states. Rules the server deleted (a pending one removed) leave the list. */
  applyStored(stored) {
    const forwards = new Map();
    const volumes = new Map();
    for (const n of stored.nodes || []) {
      for (const f of n.forwards || []) forwards.set(f.id, f);
      for (const v of n.volumes || []) volumes.set(v.id, v);
    }
    for (const n of this.nodes.values()) {
      // A rule added while the save was on its way still has its client id: it stays.
      n.forwards = (n.forwards || []).filter((f) => forwards.has(f.id) || isClientId(f.id));
      for (const f of n.forwards) {
        const s = forwards.get(f.id);
        if (!s) continue;
        f.host_port = s.host_port;
        f.status = s.status;
        f.restorable = false;
        if (f.status === 'pending_remove') f.removed = true;
      }
      for (const v of n.volumes || []) {
        const s = volumes.get(v.id);
        if (s) Object.assign(v, { status: s.status, size_bytes: s.size_bytes, on_host: s.on_host });
      }
    }
    // The server sets the stages of the members of a new stack instance: read them back,
    // so the next save does not write the studio's own guess over them (review r2).
    const stages = new Map((stored.nodes || []).map((n) => [n.id, n.stages]));
    for (const n of this.nodes.values()) {
      if (stages.has(n.id) && stages.get(n.id)) n.stages = clone(stages.get(n.id));
    }
    // The automatic address of a node is the server's: kept, or dropped off the management
    // network (save.py mgmt_ipv4).
    const addresses = new Map((stored.nodes || []).filter((n) => 'mgmt_ipv4' in n).map((n) => [n.id, n.mgmt_ipv4]));
    for (const n of this.nodes.values()) {
      if (n.mgmt_mode !== 'fixed' && addresses.has(n.id)) n.mgmt_ipv4 = addresses.get(n.id);
    }
    // A license sent with this save is stored: from now on the node holds its name only.
    const licenses = new Map((stored.nodes || []).map((n) => [n.id, n.license]));
    for (const n of this.nodes.values()) {
      if (n.license && n.license.content !== undefined && licenses.has(n.id)) n.license = licenses.get(n.id);
    }
  }

  /* The edited topology as plain data, kept by the browser while it is not saved (an expired
     session must not lose it): restore() takes it back. */
  snapshot() {
    return clone({
      version: this.expectedVersion,
      seq: this.seq,
      lab: this.lab,
      layout: this.layout,
      nodes: [...this.nodes.values()],
      links: [...this.links.values()],
      stacks: [...this.stacks.values()],
    });
  }

  /* Take back a snapshot of this topology; false (nothing changed) when it was taken from
     another topology version: someone saved since, the draft would undo their changes. With
     `over`, the user chose to put the draft over that newer version (a save refused for a
     conflict): the next save replaces it. An element the other save deleted comes back as a
     new one (client id), so the server does not refuse a row it no longer has. */
  restore(snap, { over = false } = {}) {
    if (!snap || !Array.isArray(snap.nodes) || !Array.isArray(snap.links)) return false;
    if (snap.version !== this.expectedVersion && !over) return false;
    const data = clone(snap);
    this.seq = Math.max(this.seq, Number(data.seq) || 0);
    if (over) {
      const rows = new Set();
      for (const n of this.nodes.values()) {
        rows.add(`n:${n.id}`);
        for (const f of n.forwards || []) rows.add(`f:${f.id}`);
        for (const v of n.volumes || []) rows.add(`v:${v.id}`);
        for (const f of n.files || []) rows.add(`x:${f.id}`);
      }
      for (const l of this.links.values()) rows.add(`l:${l.id}`);
      const keep = (kind, id) => (typeof id !== 'number' || rows.has(`${kind}:${id}`) ? id : this.clientId());
      for (const n of data.nodes) {
        n.id = keep('n', n.id);
        n.forwards = (n.forwards || []).filter((f) => !(f.removed && !rows.has(`f:${f.id}`)));
        for (const f of n.forwards) f.id = keep('f', f.id);
        for (const v of n.volumes || []) v.id = keep('v', v.id);
        for (const f of n.files || []) f.id = keep('x', f.id);
      }
      for (const l of data.links) l.id = keep('l', l.id);
      const instances = new Set([...this.stacks.values()].map((s) => `s:${s.id}`));
      const moved = new Map();
      for (const s of data.stacks || []) {
        if (typeof s.id === 'number' && !instances.has(`s:${s.id}`)) {
          const fresh = this.clientId();
          moved.set(String(s.id), fresh);
          s.id = fresh;
        }
      }
      for (const n of data.nodes) if (n.stack !== null && n.stack !== undefined && moved.has(String(n.stack))) n.stack = moved.get(String(n.stack));
    }
    this.lab = data.lab || {};
    this.layout = data.layout || {};
    this.nodes = new Map(data.nodes.map((n) => [n.uid, n]));
    this.links = new Map(data.links.map((l) => [l.uid, l]));
    this.stacks = new Map((data.stacks || []).map((s) => [s.uid, s]));
    return true;
  }
}
