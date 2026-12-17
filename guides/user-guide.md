# NetStudio: user guide

For the people who build and run labs. Hosts, images, templates and user roles are the
administrators' side, in `guides/admin-guide.md`.

Written from NetStudio 0.1.0. A lab is a containerlab topology (nodes and links) plus its
settings. It runs on one lab host, chosen when the lab is created.

## 1. Roles and access

Your role, given by an administrator, decides what you can do; the shares of a lab decide which
labs you see. You sign in through the SSO, or with a local account that an administrator made
for you: ask an administrator for one. With a local account, change your password from the user
menu (**Change password**).

| Role | On the labs you can see |
|---|---|
| Administrator | Everything, on every lab. |
| Lab user | Creates labs. Edits, starts and stops the labs they own or that are shared with them **read-write**. Reads (and exports, but does not duplicate) the labs shared with them **read-only**. |
| Viewer | Reads the labs shared with them (topology, map, state, access, configurations, Git status). No action, even through a read-write share. |

A lab has one owner. Who opens it is chosen in the **New lab** dialog (Access) and later in
Settings > **Shares**:

- **Everyone**: every user, at one level (**Read-only**, **Read-write** or **Admin**). Viewers
  stay read-only.
- **Selected users and teams**: the users and teams you tick (the dialog gives them one level;
  change each level in Settings > Shares). Nobody ticked: only you and the administrators.

You get the highest access among the Everyone access, your own share and the shares of your
teams. Only the owner, administrators and users with admin access change the shares.

**Read-only access** shows the same pages with the actions disabled, and says why on the
disabled button. The studio opens locked, with a callout "Read-only access: the topology cannot
change". A lab you have no access to does not show at all.

## 2. Labs

The **Labs** page lists the labs you can see: name, owner, host, state, number of nodes, last
start, tags, with filters (host, state, owner, team, tag) and a search on the name. Each row has
quick actions: start, stop, open the map, open the studio.

- **New lab**: name (letters, digits and `-`, unique on the host: containerlab uses it in
  container names), **host**, description, tags, and **Access** (Everyone or selected users and
  teams, section 1). The lab starts as a `draft` and opens in the
  studio. The host never changes: the access addresses and app volumes of the lab live on it.
- **Import**: a new draft lab from a `.clab.yml` file, or from a zip of it with its files (the
  zip Export gives, or a folder you zipped: the topology file at its root or in one folder), on
  the host you choose. Nodes whose kind matches no template are refused
  with the reason; `volumes:` and the `binds:` of host paths are ignored (add volumes in the
  studio); a `binds:` entry of a file of the zip becomes a **file** of the node.
  - Each `startup-config` file of the zip becomes version 1 of its node (origin "Imported with
    the lab"); a `.clab.yml` alone cannot bring them: upload them afterwards on the
    Configurations tab. `exec` commands are kept (node property in the studio), and so are
    `type`, `credentials`, `license` (a file of the zip), `entrypoint`, `cmd`,
    `startup-delay`, the `wait-for` of `stages` and the keys of the Advanced section, from the
    node, its kind or the `defaults` of the file, as containerlab reads them.
  - On a RouterOS, FortiGate or C8000V template that names its interfaces `eth<n>`, link ends
    named as the vendor names the ports (`ether2`, `port2`, `Gi2`) become the `eth<n>`
    containerlab uses for them (`ether2` is `eth1`); a warning lists them. Manage does the same.
  - An image not in the library takes the library image of the same repository and tag
    (`ceos:4.35.3F` becomes `registry.example.com/netos/ceos:4.35.3F`), else the template
    default; the warning names both.
  - The lab gets its management subnet at the import. Fixed `mgmt-ipv4` addresses outside it
    keep their last byte in it; the warning shows each old → new address and the startup
    configurations that still hold an old one: fix them on the Configurations tab before the
    first start (NetStudio never rewrites configurations).
- **Manage a lab started by hand** (host page, Unmanaged tab, **Manage**): copies a containerlab
  lab started on the host outside NetStudio into a new draft lab of that host. NetStudio reads
  its topology file and startup configurations on the host, then the dialog shows the nodes
  (template, image found in the library or not), the warnings, and a new management address
  per node in the lab subnet (same last byte; edit it, or empty it for Automatic). Labs started
  by hand whose nodes are all in the topology file of another one are managed with it (one row,
  "also r4-xe from multivendor-r4"). Each startup configuration becomes version 1 of its node
  (origin "Host"); the dialog lists the configurations that still hold an old management
  address: fix them on the Configurations tab before the first start. The lab started by hand
  keeps running: stop it on the host (`containerlab destroy -t <file>`, shown on the lab page)
  before the first start. A lab with the same name as one started by hand does not start, and
  cannot be stopped by NetStudio, until that one is gone; its deletion leaves the containers of
  that name on the host.
- **Duplicate** (lab More menu, read-write access to the lab: the copy carries the node
  licenses; a read-only share sees it disabled): a new draft with the same topology, port forwards, volume
  definitions and saved configurations, on the same host or another one. Host ports are
  allocated again; volume data is not copied; the Git link is not copied. Fixed management
  addresses move into a subnet of the copy, keeping their last byte (the message names each
  move: fix the startup configurations that hold the old one).
- **Export**: a zip with the generated `.clab.yml` and the startup configurations (no volume
  data).
- **Delete** (stopped or draft lab): deletes the lab, its saved configurations, its files and its
  volumes on the host, after a confirmation that names the volumes and their size. A linked Git
  repository is not touched.

The lab page has the tabs **Map** (default), **Nodes**, **Topology**, **Access**,
**Configurations**, **Activity** and **Settings**, with the lab state and actions on top.

## 3. The cabling studio

Open it with **Open studio** in the head of the lab page (next to Start or Stop), from the
Topology tab, or from the studio action of the lab list. The button says **Open studio
(read-only)** when you cannot change the topology: read access, or a lab that is not draft or
stopped.

- **Left**: the palette of templates, by category (Routers, Firewalls, Apps), with a search.
- **Center**: the canvas. Pan, zoom, fit to screen, grid snapping. While you add nodes, the view
  fits again after each one, until you zoom or pan yourself; the fit button works at any time.
- **Right**: the inspector of the selected node or link; with nothing selected, the lab summary
  (management subnet, outbound access, nodes on the management network with their addresses,
  memory estimate) and the shortcuts.
- **Top bar**: lab name, host and state, Management network, Validate, YAML, Start or Stop, Save.

| To | Do |
|---|---|
| Add a node | Drag it from the palette (or `+` drops it in the middle). Its name (`r1`, `fw1`, `app1`...) can be changed. |
| Cable two nodes | `Shift` + click the first node (or right-click it, **Create link**), then click the other one. NetStudio picks the next free interface on each side; change it in the link inspector from the free interfaces. `Esc` cancels the link in progress. Nodes can be moved at any time. |
| Select several | `Ctrl` (or `Cmd`) + click; `Shift` + click also adds a node once another node is selected. |
| Copy, paste nodes | `Ctrl` + `C`, `Ctrl` + `V`. |
| Delete the selection | `Delete`. Deleting a node deletes its links after a confirmation, which also names its volumes. |
| Save | **Save** or `Ctrl` + `S`. |

### 3.1 Node properties

Name, template, image (another image of the library when the template allows it; the
FortiGate, PAN-OS, Nexus or Catalyst images an administrator built from a vrnetlab recipe are
library images like the others, and a new build can become the default of its template), startup
configuration, environment variables, **exec commands** (one per line: containerlab runs them in
the node once it is up, at each start), CPU and memory limits, label shown on the canvas,
management network (on or off for apps; automatic or fixed address), **port forwards**
(section 5) and, for apps, **volumes** (section 4.2). When a node is added, the default port
forwards and volumes of its template are proposed; keep or remove them.

**Advanced** (General tab, collapsed until used): the containerlab type and login (empty: the
template ones; the login is the one users see on the Nodes tab), a license file replacing the
template license (stored encrypted, written in the lab folder at each start, never shown back
nor exported), entrypoint and command, a startup delay, **Wait for** (one `node:stage` per line,
for example `r1:healthy`: this node is created once `r1` is healthy), enforce or suppress the
startup configuration (enforce is also set when you choose a saved version), and **other
containerlab keys** in YAML or JSON: `user`, `labels`, `sysctls`, `devices`, `cap-add`,
`shm-size`, `dns`, `restart-policy`, `healthcheck`, `aliases`, `mgmt-ipv6`. Keys that reach the
host (`privileged`, `runtime`, `binds` of host paths...) are refused, and so are labels whose
name starts with `netstudio.`: NetStudio sets those itself on the containers it starts.

**Files** (General tab): files NetStudio writes in the lab folder at each start and binds into
the node at a path you choose, read-only unless you untick it: a patched launch script, an
interface mapping such as cEOS `EosIntfMapping.json`, an extra configuration file. Upload one (1
MB at most) or add an empty text file and edit it in place.

**Ubuntu VM** (template of the kind `generic_vm`): a Linux virtual machine in which you run
Docker containers (`docker` and `docker compose`, no `sudo` needed). Log in as `clab` /
`clab@123` from the Terminal (SSH) or the Console (serial). Its data interfaces are `eth1` and
up. The VM has 2 GB and 1 vCPU; set `QEMU_MEMORY` (MB) and `QEMU_SMP` in its environment
variables for more, with a memory limit above `QEMU_MEMORY`. The first start takes about
2 minutes (Docker is installed then), the next ones about 40 s. Before you use it:

- **Stop** loses everything inside the VM: Docker, its images, your containers and their data.
  **Pause** keeps them.
- Only these ports of the VM can be reached from outside: TCP 22, 80, 443, 830, 6030, 8080,
  9339, 32767, 50051, 57400 and UDP 161. Publish your containers on one of them (`-p 8080:80`)
  to reach them with a port forward or the lab gateway.
- The VM needs Internet access at its first start, to install Docker.

Link properties: the two interfaces, an optional label and MTU. An interface is used by one link
at most; a node cannot be linked to itself.

### 3.1.1 Stacks (tools in a lab)

The palette has a **Stacks** group (Prelude Collector, Maestro, Topology Engine, and those an
administrator wrote). Drag one onto the canvas, or use **+**: it adds an instance
(`collector1`) and one node per member (`collector1`, `collector1-db`), drawn as one group
with the logo of the tool. Click the **+** next to its name to unfold it: each member is drawn
with its own icon (a server, a database). Click the logo to see the instance: its members (click
one to edit it), **Expand** to draw them, and Delete, which deletes the instance and all its members (their volumes after
confirmation). A member keeps its name, has no data link and is not copied alone; its image,
resources, environment, volumes and forwards change like any node. Its environment shows
placeholders such as `${node:db}` and `${secret:db_password}`: NetStudio replaces them when
the lab starts (the passwords are generated per instance and never shown). On the map the
instance is one icon: click it for the tool address (copy it into the browser), the login,
and Terminal and Restart for each member.

**Provisioning a tool.** A tool whose stack has provisioning steps (the Collector does) is set up
by NetStudio after the first start of the lab: it creates its own account `netstudio` in the tool
and calls the tool API from the lab host. The instance panel has a **Provisioning** section: the
account and its password (users with write access), the settings of the tool (the AS number of the
BGP peers of the Topology Engine, for example: empty uses the default, a new value applies at the next
provisioning), the routers (untick one to leave it out),
the last run step by step, and **Provision** to run it again (lab running, write access). A
failed run can run again; what it already made is kept.
**Back to the start state** creates the containers of the tool again with empty data and runs the
provisioning again from nothing. Only the tool restarts, the rest of the lab keeps running (a paused
lab must be resumed first).

**Logs and files of a tool.** In the instance panel of the map, each member has **Logs** (the last 50 to
1000 lines of its container output, with a Refresh; the secrets and tokens of the lab are shown as
`***`) and a button per volume on the host (**Files**: a folder at a time, then **Get** to download
one file up to 1 MB, once). Both need write access to the lab and read only: they change nothing.

**Packs of a lab.** A pack is one demo: for each stack it sets up (Collector, Maestro...), the steps of
its tool, and files shared by them. Choose the packs once for the lab, in its **Packs** tab: add, remove,
move one up or down, choose its version. Each instance receives the section of its stack, after the
steps of the stack; the tab shows what each instance receives and the steps it takes. A lab starts with no
pack. In the studio, the packs are managed in the side panel too:
with nothing selected, the panel of the lab lists its packs (order, version, add, remove, Apply the
packs, and the provisioning of each instance: a click selects it); the panel of an instance ticks
the packs it receives and adds one with a section for its stack. These changes are saved at once,
not with Save. No Git link is needed.

**What was provisioned.** The Provisioning section of the instance panel and, under each instance, the Packs tab list what the last run did, step by step (done, already there, failed), with the router each step ran for (a credential set, a device, a subscription...), and the names of the values it kept. Never the values: a token or a password is not shown there.

### 3.2 Save, validate, preview

- Changes are saved explicitly. The top bar shows "Unsaved changes", and leaving the page asks
  first. The canvas layout is saved with the topology and reused by the map.
- **Validate** (also run on save) lists the errors on the element they concern: duplicate node
  name, interface out of range or used twice, image missing from the library, invalid startup
  configuration, invalid or duplicate volume name or mount path. A lab with errors can be saved
  but not started, except when a value cannot be read (a CPU `abc`, an environment line without
  `=`) or a node port is forwarded twice: the field keeps what you typed with the error, and the
  save is refused until you fix it. Warnings do not block: image not yet on the host (sent at start), node without
  links, memory estimate above the free memory of the host.
- **YAML**: the `.clab.yml` NetStudio will deploy, generated from the topology as edited (unsaved
  changes included), read-only, with a Copy button.

### 3.3 When the studio is read-only

- **Deployed lab** (running, degraded, paused, or an operation in progress): nodes, links,
  volumes and the management network are locked. Port forwards can still be added and removed:
  they are saved as pending (section 5.2). To change the topology, **Stop** the lab (a pause is not
  enough), edit it, start it again.
- **Host offline**: the lab state is unknown and the topology is read-only; port forwards can
  still be changed as pending. The lab page says since when the host is offline and the last
  state NetStudio knew.
- **Read-only share or Viewer role**: everything is locked; you can look at the topology, its
  YAML and its validation.

## 4. Management network and volumes

### 4.1 Management network

Each lab has its own internal management network, on a subnet of the host pool given at the
first start and kept until the lab is deleted. It links the management interface of the nodes,
so apps reach the routers as a real network operations tool does (gNMI, SNMP, NETCONF, SSH,
syslog...).

- Every router and firewall is on it. Apps are on it by default; an app can be taken off it (it
  then cannot have port forwards).
- Each node gets an address in the subnet, automatic and kept from one run to the next, or fixed
  by you. The first address is the gateway.
- Nodes reach each other by node name (`spine1`) as well as by address.
- Labs never see each other, even on the same host.
- **Outbound access** (on by default): nodes reach the outside through the host (packages,
  telemetry or syslog to an outside server). Off: only the nodes of the lab; port forwards keep
  working.
- **External network.** When an administrator declared external management networks on the
  host (admin guide 4.1.1), the new lab dialog, Import, Manage and Settings > Management network
  offer **Management network: Isolated** (default) or **External: <network>**. On an external
  network the nodes join a network of the host bridged to the outside: the lab uses its subnet
  and gateway, keeps its fixed addresses (Import and Manage do not re-address them, so the
  startup configurations stay valid), has no NAT (outbound access does not apply), and may share
  the network with other labs. It is **not isolated**: the nodes reach, and are reached by,
  everything on that segment; the lab page and the start dialog remind you. The start is refused
  while the network is missing on the host, or when an address of a node is already used on it
  (by another lab, a container such as the lab started by hand, the host or the gateway): the
  message names it.
- These settings change only while the lab is stopped or draft (Settings > Management network,
  or the studio). The **Management network** toggle of the studio and of the map draws it as one
  device linked to every node, with each node's address.

### 4.2 Volumes (apps)

An app is recreated from its image at each start after a stop. A **volume** keeps one folder
of an app from one run to the next: a name (letters, digits and `-`) and an absolute mount path,
both unique on the node.

- Kept by: pause and resume, stop, start, Apply now, node restart, image change,
  mount path change, renaming the node or the lab.
- Deleted, always after a confirmation that names the volumes and their size: removing the
  volume or deleting its node then saving; **Clear** on a volume (Nodes tab, lab stopped): the
  next start creates it empty; deleting the lab. If the host is offline, the deletion runs when
  it comes back.
- Volumes are added, edited, removed and cleared only while the lab is stopped or draft.
- Their size shows in the studio, the map node panel and the Nodes tab.
- Volume data stays on the host: NetStudio does not copy, back up, export or send it to Git.
  Routers and firewalls keep their state through saved configurations instead (section 7).

## 5. Access to the nodes: port forwards

### 5.0 Lab gateway (web apps)

When the administrator sets a gateway domain (`GATEWAY_DOMAIN`), a forward marked as a **web
app** (HTTP or HTTPS) also gets a stable address with no port:
`https://<node>-<lab number>.<domain>`, for example `https://atlantic-maestro-9.lab`.
The Gateway column of the Access tab shows it with its state: **Published**, **Being published**
(a few seconds after a change), greyed while the lab is not running or until the redeploy of a
pending rule. A second web port of the same node is named `<node>-<port>-<lab number>`.

- The template says which of its ports are web apps (Web app column of "Other port forwards");
  a new forward takes it ("From the template" in the add dialog), or you choose HTTP or HTTPS.
- The pencil of a row changes it at once, in any lab state: no restart.
- The gateway checks nobody: anyone who can reach it opens the app, which keeps its own login.
- "No gateway address" on a row: its name is used by another forward of the lab (nodes `edge`
  and `Edge`, for example); rename one of the nodes.
- API and MCP: `lab_access` gives `web` and `gateway` for each forward; `PATCH
  /api/v1/labs/<id>/forwards/<fid>` and the tool `set_forward_web` change it.

### 5.0b SSH config (ssh by node name)

Access tab > **SSH config**: a file with one entry per SSH (port 22) and NETCONF (port 830)
forward of the lab. Save it in `~/.ssh/netstudio/` and put once, at the top of
`~/.ssh/config`:

```
Include ~/.ssh/netstudio/*.conf
```

Then `ssh atlantic-pe1-9` (node `atlantic-pe1` of lab 9) instead of a host and a port, and
`atlantic-pe1-9-netconf` for NETCONF (ncclient, Ansible and `scp` read the same file). The
login of the node is filled in; type its password. Host keys are not checked, since a redeploy
changes them. Every lab at once, kept up to date by a scheduled task:

```
curl -s -H "Authorization: Bearer $TOKEN" https://netstudio.example.com/api/v1/ssh-config \
  > ~/.ssh/netstudio/all.conf
```

### 5.1 Rules

A port forward publishes a port of a node on a port of its host: node, node port, protocol
(`tcp` or `udp`), host port (automatic from the host range, or chosen in it), optional
description. Its access address is `<host public address>:<host port>`, with a copy button and,
for SSH, a ready-to-use command (`ssh admin@lab-host-1 -p 20022`). A rule without a description
is named after the management service of its template on that port (SSH, NETCONF, gNMI...),
else after the usual service of the port, else "Port 8080". The login of each node is in the
Login column of the Nodes tab.

Usual node ports: SSH `22/tcp` (proposed by default on routers and firewalls), NETCONF
`830/tcp`, gNMI `57400/tcp` (depends on the vendor), HTTPS `443/tcp`, SNMP `161/udp`.

- Rules are managed in the node inspector of the studio, the node panel of the map, and the
  **Access** tab (every rule of the lab).
- A host port is unique on the host, across every lab; a port already taken is refused with the
  lab that uses it.
- A node port and protocol are forwarded once per node: a second rule for `22/tcp` on the same
  node shows an error on its row, and the lab is not saved until it is removed or changed.
- Forwarded ports are open to any source that can reach the host. The node sees the real client
  address.
- Host ports always come from the host range, never a well-known port: clients connect to a
  non-standard port (`lab-host-1:20830` for NETCONF). For BGP with an outside router, that router
  must support a remote port; a session opened from the lab needs no forward, only outbound
  access.

### 5.2 Changes on a deployed lab, Apply now

Docker publishes the ports when the containers are created, so a change applies only when the
lab is deployed again:

- On a stopped or draft lab, rules apply at the next start.
- On a running, degraded or paused lab, an added rule shows **pending**, a removed one **pending
  removal**, and the lab shows how many changes wait. The host port of a pending rule is reserved
  at once, so its address will not change. **Discard** puts a pending rule back as deployed.
  Pause and resume do not apply them.
- **Apply now** (Access tab, map node panel, studio) redeploys the lab to apply them, as one
  operation: extract the configurations (checked by default), stop, start. The dialog lists,
  before you confirm: the changes, the downtime estimate from the last start, the sessions that
  are cut, the running state that is lost, what each app keeps (its volumes) and loses, the nodes
  that restart with their current startup configuration, who else works on the lab (they are
  notified), and the image updates that will be pulled. If an extraction fails, nothing is
  stopped and you choose to go on or cancel. Apply now is refused, with the reason, while the
  host is offline or in maintenance, the lab has validation errors, or another operation runs.

### 5.3 Web terminal

**Terminal** (Nodes tab, icon in the actions of each node; node panel of the map) opens a shell on the node
in the browser, from the lab host: no port forward and no SSH client needed. It needs write
access on the lab and a running node.

- Routers and firewalls: SSH signed in with the login of the node (the one the Login column of
  the Nodes tab shows); an IOS-like CLI that lands at `>` is taken to the privileged prompt with `enable`.
  Apps: a shell in the container (bash, else sh).
- The dialog resizes from its bottom-right corner. Copy and Paste buttons, or Ctrl+Shift+C and
  Ctrl+Shift+V; Escape goes to the node, not to the dialog. **Open in a new tab** moves the
  session to a page of its own.
- The cross, `exit`, 15 minutes without typing, 4 hours, or a stop, pause, Apply now or node
  restart end the session; the terminal then says why and offers **Reconnect**. A short network
  cut or a reload of the page does not end it; leaving the page ends it within a minute.
- At most 4 terminals at once per user. Each one is a line of the lab Activity (who, node, when,
  how long); what you type is not recorded.
- A warning in the terminal says that the node presented another SSH host key than in the
  previous terminal of the same container.

## 6. Run a lab

### 6.1 Start

**Start** (lab page, studio, lab list) checks the lab (valid, host online and not in
maintenance, host ports free), sends the missing images to the host, writes the
`.clab.yml` and the startup configuration of each node, creates the app volumes that do not exist
yet, deploys, and records the state and management addresses of each node.

The start dialog lists **which configuration each node boots with**: "Saved vN" or "Template
default" (section 7.3). It also warns when the host cannot run some nodes: VM-based nodes
(FortiGate, PAN-OS, N9Kv, C8000V, OcNOS, RouterOS, generic VM) on a host without `/dev/kvm`, or
any image on a host that is a container. You can still start; ask an administrator for another host.

**Image updates**: for images that come from a registry, the dialog lists those with a newer
version (copy in the library, version in the registry, other labs using it), with "Pull the new
versions before starting" (unchecked by default, one checkbox per image). The new copy replaces
the library copy, so other labs get it at their next start. With the lab setting **Update images
at start** (Settings > General) on, the option is checked and the dialog is skipped when nothing
else needs a choice. A registry that cannot be reached does not fail the start: the library copy
is used and the log says so.

The start runs in the background: the lab page shows its steps and live log, and you get a
notification when it ends; it stays in the corner until you close it, as error notifications
do. Closing the browser does not stop it.

### 6.2 Stop, pause, resume

Three words, three results:

- **Stop** (the default of the Stop dialog): the containers are removed from the host. The lab,
  its topology, its saved configurations and its app volumes are kept; the running state of the
  nodes is lost, and the next start rebuilds every node from its startup configuration.
- **Pause** (the other choice of the Stop dialog): containers stopped and kept on the host;
  resume is faster and nodes come back with their disk state. CPU and memory are freed; disk,
  ports and subnet stay used. An Ubuntu VM keeps its Docker containers and data only through a
  Pause (section 3.1).
- **Delete** (More menu, stopped or draft lab only): the lab itself is removed from NetStudio.

"**Save configurations before stopping**" is checked by default: it extracts the running
configuration of each router and firewall into a new saved version. If a node's extraction
fails, the stop waits and asks: stop anyway, or cancel. A paused lab can be resumed or stopped
(no extraction from paused nodes: the next start uses the configurations saved before the
pause). Host ports, the management subnet and the volumes stay reserved for the lab until it is
deleted, so access addresses and app data do not change.

### 6.3 States and other actions

| State | Meaning |
|---|---|
| `draft` | Never deployed. |
| `deploying`, `pausing`, `resuming`, `stopping` | An operation is running; the buttons wait for it. |
| `running` | Every node is up. |
| `degraded` | Deployed, but a node is not running, or the containers on the host differ from what NetStudio expects; the page shows what differs. |
| `paused` | Containers stopped, kept on the host. |
| `stopped` | Nothing on the host; topology and configurations kept. |
| `failed` | The last operation failed; the Activity tab has the log. Retry, or force stop. |

A running node is not always usable yet: a VM-based router boots for minutes inside its
container. Per node, the Nodes tab, the map and its node panel show:

- **Booting** (blue, "since 14:02"): the container runs and its Docker healthcheck says it is
  still starting (or unhealthy).
- **SSH ready** / **No SSH yet**: the lab host tried port 22 of the node's management address.
  "not checked" for a node off the management network; "no SSH" for an app that has none.
- **Ready**: up, not booting, and answering SSH (or its healthcheck says healthy).

While a node of a running lab is not ready, the head of the lab page says "3 / 5 nodes ready";
hover it for the names. NetStudio checks every 30 s while a node boots, then every 5 minutes.

Also on a deployed lab: **Restart** one node, **Extract** configurations now (section 7.1),
**Refresh** the state. **Force stop** (when an operation failed or the host is unreachable)
marks the lab stopped and cleans the host when it comes back.

### 6.4 The map

The Map tab draws the lab with its live state: node colours (running green, booting blue,
exited red, paused amber, unknown grey, as the badges of the Nodes tab), refreshed in place
while the lab is deployed. The legend gives the state of the lab first, the node colours
after it. Hover a node for its template,
image, management IP, state, since when it boots and whether SSH answers. Click a node for its panel: how to reach it (address, login, Terminal), the
actions your access allows (restart, stop, extract configuration), port forwards with their
commands to copy, saved configurations; right-click gives the same actions. The panel opens on
the left of the map, and the map moves aside when the node would be under it. Click a link for its endpoints. Zoom, pan,
fit, full screen, and export as SVG (the file looks like the map on screen, in the current
theme, with the whole drawing). In full screen the map keeps the lab name and state at the
top, dialogs and notifications open over it, and **Exit full screen** (or Escape) brings the
page back. A stopped or draft lab shows its topology without state.

Drag a node to move it when the drawing is cramped; its links follow. The new layout stays
while the browser tab is open. **Save layout** (write access) keeps it for everyone, the studio
included, even while the lab runs. **Reset layout** puts back the saved positions.

### 6.5 Resource use

While the lab is deployed, the Nodes tab shows **Resource use** under the node table (one line
until the host has sent a sample of the lab): CPU (100 % is one core,
as `docker stats` counts it) and memory of the nodes. Each node is a band of its own colour,
stacked, so the top of the stack is the total of the lab; the memory chart adds the memory
limit of the nodes as a dashed line. The legend under the charts names the nodes; hover the
chart for the values and the total at that time. Pick 1 hour, 24 hours, 7 days, or **Custom**
with a start and an end within the last 7 days (samples are kept 7 days).

### 6.6 Activity

The Activity tab lists every operation of the lab (start, stop, extraction, port forward changes,
topology saves, volume operations, image transfers, Git operations) with who, when, the result and
the full log. An extraction or a **Run command** that failed on some of its nodes reads
**Partly failed** (its end notification is a warning); on every node, **Failed**. On the
Activity page of an administrator, the **Failed** filter lists both.

## 7. Node configurations

NetStudio extracts the running configuration of routers and firewalls, keeps versions of it, and
uses one as startup configuration at the next start. The top of the Configurations tab sums it
up: **Saved versions** are what a node boots with, **Extract** reads the running configuration
into a new version, **Git** syncs the versions with a repository. In the versions table, the
version the node boots with at the next start is marked **boots next**, and the origin says how
each version was made. Apps have none (they keep data in volumes).
Whether a node extracts depends on its template: **Configuration extraction** on the template
(set by an administrator on the Templates page). Only some kinds can extract (SR Linux, cEOS, cRPD,
FortiGate, PAN-OS, Nexus 9000v, Catalyst 8000v): Cisco XRd and Linux templates never extract
(the switch is forced off). Extraction is only about reading the running configuration back:
every router and firewall keeps saved versions and boots with them, whether it extracts or not.
A Cisco XRd node gets its versions by **Upload a configuration**, from the `startup-config` of an
imported or managed lab, or by a Git pull; the Configurations tab lists it with its versions and
says "Extraction not available for this kind: upload or pull from Git" instead of an Extract
button.

### 7.1 Extract

- **Extract now** for one node (Configurations tab, node table, map panel), or **Extract all
  configurations** (Configurations tab, More menu, map context menu) with an optional comment
  ("BGP OK").
- Only from a **running** node. Nodes not running are named in the dialog and skipped; the
  others are extracted. A failure on one node does not block the others; the end notification
  lists the failures with the reason.
- Automatically at stop and before Apply now, while their option stays checked.
- Each extraction creates a new version per node: date, author, origin (Extracted on demand,
  Extracted at stop; versions also come from Uploaded, Pulled from Git, Copied from the host and
  Imported with the lab) and comment.

### 7.2 Manage versions

Configurations tab, per node: list of versions, view, compare two versions (diff), download,
delete, **pin** (a pinned version is never cleaned up; unpinned versions beyond the last 20 per
node are deleted, oldest first). **Upload a configuration** adds a file by hand as a new version (a
text file, or a tar archive for a configuration made of several files). **Download all (zip)**
gives the current configuration of every node.

### 7.3 Boot with a saved configuration

Per node, **Boots at next start with**:

- **Latest saved version** (the default once a version exists);
- **a specific version** you pick;
- **Template default** (back to the initial state).

**Reset all to template defaults** does it for the whole lab; saved versions are kept. The node
list of the Configurations tab and the start dialog show what each node boots with. The choice
applies at the next start (after a stop, or with Apply now), or at a **Restart** of the node
when its kind reads the file again at boot (below); it never touches a running node.

**Restart a node with a new version.** When the version a node boots with changed since the
lab started (a new upload, another version chosen), **Restart** writes it on the host before the
restart, where the kind reads it at boot: cEOS, SR Linux (JSON versions), cRPD, FortiGate,
PAN-OS, Nexus 9000v and Catalyst 8000v. What the node saved in that file since the start is
replaced: extract first to keep it. Cisco XRd (and an SR Linux CLI version) applies a new version
only at the next start: the restart dialog says so, and says which version the node boots with
and which one the host has.

**Non-ASCII characters on VM-based nodes.** FortiGate, PAN-OS, Nexus 9000v, Catalyst 8000v and
OcNOS (vrnetlab) get their startup configuration typed line by line on the serial console of the
virtual machine: a non-ASCII character (an em dash `—` in a comment, an accent) can hang the
boot. Such a version is kept, with a warning at upload, Import, Manage and Git pull, on its row
of the Configurations tab, and in the start and restart dialogs. **Save an ASCII copy** on the
row adds a new version with those characters replaced (`—` with `-`, `é` with `e`, curly quotes
with straight ones...), comment "ASCII copy of vN".

Known limit: containerlab expands `${VAR}` and `{{ ... }}` in startup configuration files, so a
saved configuration that contains them (in a description, a banner) comes back changed at the
next start.

## 8. Git repository

A lab can be linked to a Git repository outside NetStudio (GitLab, GitHub, Gitea...), so that its
router and firewall configurations are reviewed and edited with the rest of your team's code and
brought back into the lab. Only NetStudio talks to the Git server; the lab hosts never do.

### 8.1 Link a repository

Settings > **Git repository** (write access needed):

- **Repository URL**: SSH (`git@gitlab.example.com:network/labs.git`, or
  `ssh://git@gitlab.example.com:2222/network/labs.git` for another port) or HTTPS
  (`https://gitlab.example.com/network/labs.git`, with no user or token in it).
- **Branch** (default `main`): created by the first push if it does not exist.
- **Folder** (default: the lab name): several labs can share one repository, one folder each.
  Leave it empty for the root of the repository (`configs/<node>.cfg` at its top): NetStudio
  then writes only `configs/` and `<lab>.clab.yml` there.
- **Authentication**: SSH key (default), HTTPS token, or None (public repository, pull only).

### 8.2 SSH key: the GitLab deploy key

NetStudio generates the key; you install its public half on the repository.

1. Choose **SSH key**, fill in the URL, branch and folder, and **Save**. NetStudio generates an
   ed25519 key pair for this lab and shows the **Public key of the lab**
   (`ssh-ed25519 AAAA... netstudio-<lab>`). The private key never leaves NetStudio.
2. Copy the public key (copy button).
3. In GitLab, open the project, **Settings > Repository > Deploy keys**, **Add new key**: a title
   (for example `netstudio-<lab>`), paste the key, and:
   - check **Grant write permissions to this key** for a key that can commit and push: the
     normal case;
   - leave it unchecked for a **read-only** key: NetStudio can then only pull (section 8.3).
4. Back in NetStudio, **Test connection**. At the first connection NetStudio shows and keeps the
   fingerprint of the Git server key (**Server key**). The badge then reads **Connection OK ·
   write access** or **Connection OK · read only**.

Test connection checks that the repository answers, that the branch exists, and whether
NetStudio can write (a dry-run push: nothing is sent). "Credentials refused: add the public key of
the lab on the repository as a deploy key" means the key is not installed yet, or on another
project.

- **New key** replaces the key pair: the old deploy key stops working. Install the new public key
  in GitLab (and delete the old one there), then test again.
- **Server key changed**: if the key of the Git server changes later, every Git operation of the
  lab is refused until a user with write access accepts the new fingerprint, shown next to the
  kept one. Accept it only if the change is expected (server reinstalled or moved).
- **HTTPS token** instead: a user name and an access token, stored encrypted, never shown back
  (for a GitLab project access token any user name works, for example `oauth2`; a deploy token
  needs its own user name). A token with read access only gives the same read-only behaviour.
- Changing the URL, branch or folder drops NetStudio's working copy and its commits not pushed
  yet; the saved configurations stay. **Unlink** removes the link; the saved configurations stay
  in NetStudio and the repository is left as it is.

### 8.3 Read-only repository

When the last connection test found read-only access (a deploy key without write permission, a
read-only token, or authentication None):

- **Pull** works as usual.
- **Commit** works and records the commit in NetStudio's copy, but "Push after commit" is
  unchecked and disabled, the button reads "Commit", and the commit stays "not pushed".
- **Push** is disabled everywhere, with the reason: "The last connection test found read-only
  access: NetStudio cannot push to this repository. Give it write access, then test the
  connection again."

To push later, give the key write permission in GitLab (edit the deploy key, check Grant write
permissions), or use a token with write access, then **Test connection** again. Before the
first connection test NetStudio does not know: it tries the push, which fails with "No write
access to the repository." Test the connection right after linking.

### 8.4 Files in the repository

```
<folder>/
  configs/spine1.cfg       one file per router and firewall
  configs/fw1/             a folder when the configuration of a kind is several files
  files/spine1/motd        the node files, never the license files
  <lab>.clab.yml           the generated topology
```

Apps have no configuration. The topology and the node files are written at each commit, even
when no node is checked: the repository holds what **Export** gives, except the packs, so a
customer can run the lab from it with containerlab. NetStudio never reads them back: a pull
brings back the configurations only.

### 8.5 Status

The Git bar at the top of the Configurations tab shows the repository, branch and folder, the
last pull and push, the commits not pushed (made in NetStudio, not in the repository yet), and
the new commits of the repository (touching the lab folder) not pulled yet. Click a count to
push or to preview the pull. It checks the repository when the tab opens (at most once a minute)
and every 10 minutes; **Check now** checks at once. Each node shows its Git status (hover it for
what it means): in sync, changed in NetStudio, changed in the repository, or changed on both
sides; each committed version
shows its commit (short hash, "not pushed" until pushed).

### 8.6 Commit, push, pull

- **Commit**: the dialog lists each router and firewall with the version to commit (by default
  its latest saved version; pick another version or leave the node out) and its Git status.
  Message required, prefilled from the node names and version comments. Author: you (your SSO
  name and email). "Push after commit" is checked by default. To commit the running
  configuration of a deployed lab, extract it first. A node whose file would not change is not
  committed.
- **Push** sends the commits waiting in NetStudio. If the branch moved in the repository, the
  push is refused and the dialog offers to pull first. NetStudio never force-pushes.
- **Pull** first shows a preview, before anything is written: the new commits (hash, author,
  date, message) and, per node, the diff against its latest saved version. Each changed file
  becomes a new saved version of its node, origin Git, with the commit as comment, used at the
  next start like any version: a pull never touches a running node. Files of no router or
  firewall of the lab, and the `.clab.yml`, are listed and ignored. When a file changed on both
  sides, the preview lists the node in conflict and you keep the NetStudio version or take the
  repository version, per node; there is no merge editor (do a finer merge in the repository,
  then pull).

Commit, push, pull and the link settings need write access to the lab; Viewers and read-only
shares see the status. Git operations run in the background, one at a time per lab, and do not
wait for lab operations (a pull during a start gives versions used at the following start). A
failed Git operation changes nothing in NetStudio and says why; it shows in the Activity tab.

## 9. Use NetStudio from Claude Code

NetStudio has a REST API (`/api/v1/`, described at `/api/v1/openapi.json`) and an MCP server
(`/mcp`) for agents such as Claude Code. Both act as you: they see your labs and do what your
role and your shares let you do, nothing more.

### 9.1 Create a token

User menu > **API tokens** > **New token**: a name (what it is for, e.g. `claude-code`), the
scope and the expiry (30, 90 or 365 days; administrators can also pick "never").

- **Read only**: lists, states, topologies, access information, configurations, Git status.
  Every change is refused.
- **Read and write**: also creates and edits labs, starts and stops them, extracts and uploads
  configurations, commits to Git.

The token (`nst_...`) is shown once: copy it then. NetStudio keeps only its fingerprint; a lost
token is revoked and replaced. The list shows the first characters of each token, its last use
(date and address) and a revoke button. Revoke a token as soon as you no longer need it.

### 9.2 Add the MCP server to Claude Code

The token dialog shows the command with your address and token:

```
claude mcp add --transport http netstudio https://<netstudio>/mcp \
  --header "Authorization: Bearer nst_..."
```

Then ask Claude for what you would do in the UI, for instance: "create a lab on lab-host-1 with
two SR Linux routers linked together, start it and give me the SSH commands". The tools follow
the UI: `list_hosts` and `list_templates` to choose, `create_lab`, `add_node`, `add_link`,
`validate_lab`, `start_lab` then `wait_operation` (a start takes minutes: the agent waits 20
seconds at a time, and calls again), `lab_state` and `lab_access` to reach the nodes, `node_config` to extract or
upload a configuration, `git_commit` to save it in the linked repository, `stop_lab` and
`delete_lab` at the end. An image missing from the library blocks the start: an administrator
pulls it (`pull_image`, which returns the operation to wait on), and `list_images` shows when
it is ready. The administration of images, registries, builds and pack sources has its tools too
(see the administrator guide); no tool uploads a file. Each tool says whether
it changes something; Claude Code asks you before running one that does, unless you allow it.

Good to know:

- Topology edits are refused on a deployed lab, as in the studio: stop it first.
- Stack instances are added and removed through the agent too (`add_instance`,
  `remove_instance`, or a full topology save), under the rules of the studio; the secrets of an
  instance are never returned.
- A stop, a pause or an Apply now that saves the configurations first waits for an answer when
  a node could not be saved (status `waiting_user`), as the lab page does: the agent goes on
  without those configurations (`continue_lab`) or cancels (`cancel_lab`, nothing is stopped).
- If you edit the topology in the studio while the agent edits it too, the slower one gets a
  "conflict" and reads the topology again: nobody's change is lost silently.
- Everything the agent starts shows in the Activity tab as "you via API token <name>".
- The Git link of a lab is set through the agent as in the lab settings, with write access:
  `get_git_link`, `add_git_link` (an SSH key link returns the public key to add as a deploy
  key), `set_git_link`, `test_git_link`, `renew_git_key`, `accept_git_host_key` and
  `remove_git_link` (REST: `/api/v1/labs/<id>/git/link`). An HTTPS token given to it is
  stored and never shown back. The agent can change the other settings (`update_lab`) and the shares of a lab
  you administer (`get_shares`; `add_share`, `set_share_access`, `remove_share` and
  `set_everyone_access` change one at a time, as the Shares panel; `set_shares` replaces them
  all with the list given).

### 9.3 REST API

Send the token in the `Authorization` header:

```
curl -H "Authorization: Bearer nst_..." https://<netstudio>/api/v1/labs
```

Lists are paged (`?page=`, `?page_size=` up to 200). Long actions (start, stop, extract, Git)
answer at once with an operation: read `GET /api/v1/operations/<id>` until its status is
`succeeded`, `failed` or `cancelled`. A status `waiting_user` waits for
`POST /api/v1/labs/<id>/continue` or `.../cancel`. Errors are `{"error": {"code", "message", "details"}}`.

The REST API and the MCP tools do the same things. The topology is saved whole
(`PUT /api/v1/labs/<id>/topology`, the tool `save_topology`) or edited one piece at a time:
`POST .../nodes`, `PATCH` and `DELETE .../nodes/<node>`, `POST .../links`,
`DELETE .../links/<id>`, `POST .../instances`, `DELETE .../instances/<name>` (the tools
`add_node`, `set_node`, `remove_node`, `add_link`, `remove_link`, `add_instance`,
`remove_instance`). Each edit takes an optional `expected_version` and answers a conflict when
someone saved the topology since.

The bar of the Nodes tab (start, stop, restart, extract or run a command on several nodes) is
`POST /api/v1/labs/<id>/node-actions` with `action` and `nodes`, and the tool `act_on_nodes`.
A node the action does not apply to refuses the whole request: leave it out of `nodes`.

The login of a node or of a stack instance changes in any lab state as from the Nodes tab:
`PUT /api/v1/labs/<id>/nodes/<node>/login` or `.../instances/<name>/login` with `username` and
`password` (the tools `set_node_login`, `set_instance_login`). The password is never sent back.

Import into a lab follows the Import of the lab menu: `POST /api/v1/labs/<id>/import` (the
tool `import_lab` with `replace`) takes a file into a draft or stopped lab, and into a running
one when it changes only port forwards and configurations. With `dry_run` it answers what the
file would change and writes nothing, as the first step of the dialog.

### Packs tab

The **Packs** tab of a lab (after Configurations) is a matrix: one row per pack, in the order they run,
one column per instance. A cell says what the instance receives from the pack (its steps and where
they land) and is ticked by default; untick it to leave that instance out (two Collectors, one per
site). The version of a pack opens a dialog (tags, branches, a commit; a Git pack is pinned to its
default branch at the first provisioning). Below, what each instance runs and what was provisioned. A change runs nothing by itself. On a running
lab, **Apply the packs** runs Provision on each instance a pack reaches, one after the other; otherwise the
first start applies the packs. Packs have their own Git repositories (Packs page); the Git of the lab holds no pack.

The **Export** of a lab (More menu, `export.zip`) also holds the packs of the lab at their version, under `packs/<name>/pack.json` and `files/`, as in their repository.
