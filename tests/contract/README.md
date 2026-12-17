# Daemon API contract

Each `*.json` file here is one scenario: a list of daemon calls with the response NetStudio
gives. The same files are replayed on both sides:

- **Django** (`apps/daemonapi/tests/test_contract.py`, `make contract`): runs the requests
  against the real views, in order, and checks each response.
- **Go** (`daemon/internal/api`): a fake server answers the recorded responses, and the
  tests check that the typed client sends the recorded requests and reads the responses.

## Format

```json
{
  "name": "jobs",
  "description": "What the scenario shows.",
  "vars": {"token": "nse_...", "daemon_id": 7, "secret": "...", "job_id": 41},
  "setup": {"host": "contract-host", "enrollment_token": "${token}"},
  "steps": [
    {
      "name": "enroll",
      "request": {"method": "POST", "path": "/daemon/v1/enroll", "headers": {}, "body": {}},
      "response": {"status": 201, "headers": {}, "body": {}},
      "dynamic": {"body.secret": "string"},
      "capture": {"secret": "body.secret"}
    },
    {"name": "a job is queued", "server": "queue_job", "type": "host.facts", "capture": "job_id"}
  ]
}
```

- `vars`: example values. Requests use them as `${name}` placeholders (a whole string equal
  to `${name}` takes the value with its type, e.g. a number). Responses hold the example
  values themselves, so the Go side can serve them as they are.
- `setup` (Django only): `host` creates a host with that name; `enrollment_token` gives it an
  active enrollment token with that value.
- `request`: `method`, `path` (with the query string), `headers`, `body` (JSON, or absent; a
  string is sent as raw text, to show a body that is not JSON).
- `response`: `status`, `headers` (listed headers must be present; their value is checked
  unless the header is in `dynamic`), `body` (absent for an empty body). Bodies are compared
  as JSON: every key of the recorded body must be there with the same value, and no other
  key may be there.
- `dynamic`: values the server generates (ids, secrets, dates, versions). Django checks only
  their type: `string`, `integer` or `any`. Paths are dotted (`body.host.id`,
  `headers.X-NetStudio-Version`).
- `capture`: on the Django side, the real value at that path replaces the example value of
  the variable for the next steps (ids and secrets differ from the recording).
- `server` steps (Django only) act on the server between two calls; the Go side skips them.
  Their fields take `${name}` placeholders:
  - `queue_job`: queues a job of `type` (with `payload`) for the host, through a host check
    operation, and captures its id into `capture`;
  - `revoke_daemon`: revokes the daemon of the host;
  - `add_image`: puts a ready image `reference` with `image_id` and `layers` in the library,
    with a small fixed `docker-archive` (10240 bytes: manifest and config, no layer data),
    and captures its id;
  - `move_lab_from_host` / `move_lab_to_host`: lab `atlantic` with one volume moves from
    the host to another one, or from another one to the host; the second sends
    `data` as the tar first. Each captures the job (`volume.export` / `volume.import`) into
    `capture` and its archive into `capture_archive`.
  - `send_image` / `remove_image`: an administrator pushes `image` to the host or removes
    it; captures the id of the `images.ensure` / `images.remove` job.
- `settings` on a call step (Django only): settings overridden for that call, e.g.
  `{"IMAGE_ACCEL_REDIRECT": true}` for an archive download behind Caddy.
- `"side": "django"` on a call step: an answer the daemon never sees (the `X-Accel-Redirect`
  that Caddy turns into the file); the Go side skips the step.
- `response.body_length`: for a binary body (an image archive), its length is checked instead
  of its content. The Go side serves that many bytes.
- Dotted paths go into lists by index: `body.payload.images.0.url`.

## Image jobs and the archive download

`images.json` shows them. Payload of `images.ensure`: `{"images": [{id, reference, image_id,
layers, size_bytes, url}]}`, where `layers` is the config `rootfs.diff_ids` (what Docker shows
as `RootFS.Layers`) and `url` the absolute archive URL. Payload of `images.remove`:
`{"images": [{id, reference, image_id, layers}]}`. Result of both:
`{"images": [{id, status, error}]}`, `status` in `loaded`, `present`, `error` (ensure) or
`removed`, `absent`, `in_use`, `error` (remove). A result NetStudio cannot read fails the job.

`GET /daemon/v1/images/<id>/archive` answers `X-Accel-Redirect: /_protected/images/<name>`
behind Caddy (the colon of `sha256:<hex>.tar` is sent as `%3A`), or the file itself in DEBUG
without Caddy, with `Accept-Ranges: bytes`: `Range: bytes=<from>-` resumes a cut download
(206 with `Content-Range`), a range past the end gives 416 `range_not_satisfiable`. The Go
client reads it with `Client.DownloadArchive`.

Each item of the inventory `images` is one reference: `{reference, id, size_bytes, layers}`
(`id` and `layers` from `docker image inspect`: `Id`, `RootFS.Layers`). NetStudio matches a
library image on the reference plus the config digest or the layers.

Each item of the inventory `ports` is one host port in use, once per port and protocol:
`{port, protocol, holder}`. `protocol` is `tcp` (listening sockets) or `udp` (every
bound socket), IPv4 and IPv6 merged. `holder` is `container <name>` for a port Docker
publishes for a container (lab nodes included, even when a `docker-proxy` process owns the
socket), `<command> (pid <pid>)` for a host process (`/proc/net` and `/proc/<pid>/fd`), or
`unknown process` when no process holds the socket any more. `lab.deploy` checks the host
ports of its topology against the same listing (`daemon/internal/ports`).

The inventory `labs` are the containerlab labs of the host (containers with the
`containerlab` label), `{name, netstudio_lab_id, nodes, network, subnet}`:
`netstudio_lab_id` is the `netstudio.lab` label of the lab's management network (the bridge
the daemon creates), `null` for a lab NetStudio did not deploy; `network` and `subnet`
are that network and its IPv4 subnet (empty when the nodes have none). A lab NetStudio did
not deploy may also carry `topology_file` (the `clab-topo-file` label of its containers) and
`topology_nodes` (the node names that file declares, left out when the daemon cannot read it),
which group the labs started by hand. `containers` are
`{id, name, state, lab, node}` (`state` the Docker container state, `node` the
`clab-node-name` label), plus `kind`, `image_id` and `topology_file` when not empty (the
`clab-node-kind` and `clab-topo-file` labels, the container image id), plus `health` and
`ssh_ready`: `health` is the Docker healthcheck status of a running
container (`starting`, `healthy`, `unhealthy`; left out without a healthcheck), `ssh_ready`
whether port 22 of its address on the lab management network answered with a banner starting
`SSH-` (left out when it was not probed: not running, no address on that network). The added keys are
optional both ways: an older daemon leaves them out, an older server ignores them. `volumes` are the volumes labelled `netstudio.lab`,
`{name, lab_id, size_bytes, ref_count}` (`-1` when Docker did not count them). NetStudio checks
its labs against the containers (drift) and lists the other labs as unmanaged.

## Lab and volume jobs

`labs.json` shows each lab job with the payload NetStudio queues and the result the daemon
posts. The Go tests of `daemon/internal/jobs` run these payloads through the real
handlers on a fake host and compare the results with the recording, so the server side
builds its payloads from this file.

| Type | Payload | Result |
|---|---|---|
| `lab.deploy` | `lab_id`, `name`, `yaml` (the generated topology, deployed as is; when the lab folder is gone but containers of an earlier deployment remain, it is written back first so containerlab destroys them, as for `lab.destroy`; each node carries the label `netstudio.lab` with `lab_id`, and what is left under the name with the label of another lab fails the job instead of being destroyed), `files` (`[{path, content}]`, path relative to the lab folder, content in base64), `network` (`{outbound, external}`: masquerade on or off; `external` (optional, default false) when `mgmt.network` is an external management network of the host, used as is, `external-network.json`; name, subnet and gateway come from the YAML `mgmt`), `volumes` (`[{id, docker_name, recreate}]`) | `nodes`, `volumes` (`[{id, docker_name, status}]`, `status` `created` (empty) or `existing`) |
| `lab.destroy` | `name`, optional `yaml` (written back when the lab folder is gone, e.g. daemon reinstalled), optional `lab_id` (the lab the destroy is meant for: the daemon fails the job, `the lab name belongs to another NetStudio lab`, when a container of the name or its bridge `lab-<name>` carries the `netstudio.lab` label of another lab; sent only to a daemon that reports the fact `destroy_checks_lab_id`, `external-network.json` shows a payload without it) | `ok` (nothing left but the volumes), `leftovers` (strings) |
| `lab.stop_nodes` / `lab.start_nodes` | `name` | `nodes` |
| `node.restart` | `lab`, `node`, optional `files` (`[{path, content}]` as `lab.deploy`, written before the restart: the startup configuration the node boots with when it changed since the deploy, `configs/<node>.cfg` and the copy the kind reads at boot in `clab-<lab>/<node>/`; a path elsewhere in `clab-<lab>/` is refused), optional `restart_peers` (names of other nodes of the lab: restarted after the node when a link to them was recreated) | `node` |
| `lab.inspect` | `name` | `nodes`, `links` (`[{endpoints: ["n1:eth1", "n2:eth1"]}]`, from the topology) |
| `volumes.remove` | `volumes` (`[{docker_name}]`) | `volumes` (`[{docker_name, status, error}]`, `status` `removed`, `absent`, `in_use` or `error`) |
| `config.save` | `lab`, `nodes` (names) | `nodes` (`[{name, content}]` or `[{name, error}]`, one per node of the payload, in its order; `content` in base64), `configs.json` |

A node is `{name, container_id, state, mgmt_ipv4}`: `state` is the Docker container state
(`running`, `exited`, `created`, `paused`, `restarting`, `dead`), or `missing` for a node of
the topology without a container; `mgmt_ipv4` is empty for a node off the management network
(and may be empty for an exited one). `lab.deploy` refuses a topology without
`mgmt.external-access: false`. A failed job has no result and an error text that starts with
the typed error: `invalid job`, `lab not found on the host`, `lab isolation cannot be
enforced`, `host port already in use`, `volume in use`. `config.save` fails only when the lab is not on the host or
containerlab cannot load it: a node that cannot be saved (kind without extraction such as
`linux`, node not running, not in the lab, save or read error) gets an `error` and the job
succeeds (`apps/operations/config_results.py`). `volumes.remove` fails when a volume
ends `in_use` or `error`, and still posts its result with one status per volume (as
`images.remove`).

## External management network

`external-network.json` shows a `lab.deploy` with `network.external: true` (the YAML
`mgmt.network` is the existing Docker network `clab-devmgmt`) and the `lab.destroy` that
follows: the daemon never creates, labels, isolates or removes that network. Failures (network
missing, another subnet, an address held by another container or the host) start with
`external management network not usable`. The Go test `TestExternalNetworkContract` runs the
payloads on a fake host that has the network.

The inventory may carry `networks` (optional both ways: an older daemon leaves it out, and the
server then keeps what it knew): `[{name, driver, subnet, gateway, bridge, interfaces,
masquerade, containers: [{name, ipv4}]}]`, the Docker networks of the host NetStudio did not
create; `gateway` is the address of the host on the network, `interfaces` the host interfaces
that are ports of its bridge.

## Read a lab started by hand

`read-topology.json` shows `lab.read_topology`, queued by the Manage dialog of the Unmanaged
tab. Payload: `{lab, also}`: the containerlab lab whose topology file is read, and the labs
grouped with it (optional; their containers add their image and address). Result:
`{topology_file, topology, configs, config_errors, images, addresses}`: the absolute path of
the file (the `clab-topo-file` label), its text, the `startup-config` of each node that has
one as text (`configs`) or why it was not taken (`config_errors`: outside the folder of the
topology, too large, not text, gone), and per container node its image id and management
address. A failed job (`lab not found on the host`, file gone, too large, unreadable, not YAML)
has the usual error text. The Go test `TestReadTopologyContract` builds a fake host from the
recorded result (files under a temporary root, containers in the fake Docker) and runs the
payload through the handler.

## Manage and restart: destroy a lab started by hand

`destroy-unmanaged.json` shows `lab.destroy_unmanaged`, queued by "Manage and restart" after the
user confirmed. Payload: `{lab, also, topology_file}`: the containerlab lab, the labs grouped
with it (optional) and the topology file Manage read. Result: `{ok, leftovers}` as `lab.destroy`.
The daemon refuses (failed job, nothing changed) a container with a `netstudio.*` label, a file
other than the one the containers name, a file under the lab folders of NetStudio, a file that is
gone or is the topology of another lab, and fails when a container of the group is left after the
destroy. The Go test `TestDestroyUnmanagedContract` runs the payload on a fake host.

## Resource use and prune

`stats.json`: `POST /stats` every minute, `{"containers": [{id, name, lab, node, cpu_percent,
memory_bytes, memory_limit_bytes}]}`, 202. `lab` is the `containerlab` label, `node` the
`clab-node-name` label; `cpu_percent` (percent of one core) and `memory_limit_bytes` are left out
when unknown. NetStudio stores node samples (`apps/hosts/metrics`).

`prune.json`: `host.disk_usage` (payload `{}`) and `host.prune` with their results; the Go
test `TestPruneContract` (`daemon/internal/jobs/prune_test.go`) decodes the recorded payload and
results into the daemon types, unknown keys refused. Every key is new and optional on both sides.

## Node readiness

`readiness.json`: `POST /readiness`, `{"containers": [{id, lab, lab_id, node, state, health,
ssh_ready}]}`, 202, every 30 s while a running lab container of the host is booting (`health`
`starting` or `unhealthy`) or was probed and did not answer SSH, for at most 30 min per
container; the inventory starts it again. `lab_id` is the `netstudio.lab` label of the lab
management network (left out without it), `health` and `ssh_ready` as in the inventory. An
older server answers 404: the daemon logs it once and waits for the next inventory. The nodes of
`lab.deploy`, `lab.inspect`, `lab.stop_nodes`, `lab.start_nodes` and `node.restart` results
may also carry `health` (left out without a healthcheck or when the container does not run).

## Image build

`build.json`: the `queue_build` server step builds FortiGate 7.6.7 (a source already scanned at
`commit`, a vendor file of `vendor_size` bytes, the recipe exported as `recipe_size` bytes, the
job queued; captures `job_id` and `build_id`). Payload of `image.build`: `build_id`, `recipe`
(`url`, `commit`, `path`, `size_bytes`), `vendor_file` (`url`, `name`, `size_bytes`, `sha256`,
`disk_pattern`, `disk_name`, `max_disk_bytes`), `make_target`, `version`, `built_reference`,
`image_glob`, `target_reference`,
`kvm_required`, `upload_url`, `timeout_seconds`, `min_free_bytes`, `keep_on_host`. The daemon
downloads `GET /daemon/v1/builds/<id>/recipe` and `/vendor-file` (Range resumes, X-Accel behind
Caddy), sends the `docker save` archive with `POST /daemon/v1/builds/<id>/archive`
`{"size_bytes"}` (201 new, 200 the same upload again, also once it is `verifying` or `done`:
the answer to the last chunk may be lost) then `PUT ...?offset=N` with the raw
chunk (`application/octet-stream`; 409 `offset_conflict` with the state at another offset),
then posts the result: `reference`, `built_reference`, `image_id`, `archive_bytes`,
`kept_on_host`, `log_tail`. Once the job ended the build files answer 404 `build_not_found`.
The Go test `TestBuildContract` (`daemon/internal/jobs/build_test.go`) decodes the recorded
payload and result into the daemon types, unknown keys refused. Every key is new.

## Job log

`POST /jobs/<id>/log` takes `{"seq": n, "lines": [...]}`: `seq` is the number of the first
line within the claim (the first line of a claim is 1, the next batch goes on from there).
NetStudio stores each number once (`Job.log_seq`), so a call sent again after a lost answer
adds nothing twice (`jobs.json`); a gap (lines the daemon dropped while NetStudio was
unreachable, beyond its 10000-line buffer) is logged as one "(N log lines lost ...)" line. A
new claim starts again at 1. Without `seq` (an older daemon) every call is stored.

## Headers

Every response carries `X-NetStudio-Version` (server version) and
`X-NetStudio-Min-Daemon-Version` (`DAEMON_MIN_VERSION`), errors included: an
unexpected server error is a JSON `500` `{"code": "server_error", "message": ...}` (the message
names the `X-Request-ID` of the server log), which the daemon retries like any 5xx. The daemon authenticates with
`Authorization: Bearer <daemon_id>.<secret>`.

## Facts

The `facts` object of the enroll, heartbeat and `host.facts` result has these keys
(`apps/hosts/facts.py`), all optional: `cpu_count`, `cpu_percent`,
`memory_total_bytes`, `memory_free_bytes`, `disk_total_bytes`, `disk_free_bytes`, `kernel`,
`docker_ok`, `docker_error`, `isolation_ok`, `isolation_error`, `virtualization`,
`user_namespace`, `kvm`, `destroy_checks_lab_id`. Other keys are dropped.
`destroy_checks_lab_id` (true) is not a fact of the host: it says that the daemon reads the
`lab_id` of `lab.destroy` (an older daemon refuses that key, so NetStudio sends it only then).
`isolation_ok` is the daemon's start-up check that lab isolation can work: false puts
the host in `error` with `isolation_error` as the reason; it is left out until the check gives
an answer (Docker not answering at start-up).
`virtualization` is what `systemd-detect-virt` prints (`none`, `kvm`, `lxc`...; else the
content of `/run/systemd/container`), `user_namespace` is true when `/proc/self/uid_map` is not
the identity map `0 0 4294967295` (an unprivileged container) and `kvm` whether `/dev/kvm`
exists. They only warn (host page, start dialog), never change the host status; an older
daemon that leaves them out gets no warning.

`daemon_version` is required. `docker_version` and `clab_version` are optional (the Go client
leaves them out when empty: Docker or containerlab did not answer), and each report replaces
the stored values as a whole: a heartbeat without them clears the versions of the host
(`apps/daemonapi/services/reports.py`), so the host page never shows a version the host no
longer reports. The same goes for `facts`: keys a report leaves out are cleared.

## Web terminals

`terminals.json`: the `open_terminal` server step opens a terminal on node `node` (SR Linux,
login `admin / NokiaSrl1!` from its template hint, address `address`) of a running lab `lab` of
the host, as its owner; captures `job_id` and `session_id`. `terminal_input` types `data` in
session `session`, `terminal_close` closes it, as the browser does.

Payload of `terminal.session`: `session_id`, `method` (`ssh`, `exec`), `lab`, `node`, `kind`,
`container`, `container_id` (the Docker id when known: the docker exec target), `address`,
`port`, `username`, `password` (opened only in the answer to the daemon:
the stored job keeps it encrypted), `known_host_key`, `cols`, `rows`, `max_seconds`,
`connect_seconds`. Result: `reason`, `duration_seconds`, `bytes_in`, `bytes_out`, `host_key`,
`host_key_changed`, `prompt`; a failed job has the reason as its error.

`POST /terminals/poll` `{wait (0 to 20), sessions: [{id, input_seq, cols, rows}]}` answers
`{sessions: [{id, input: [{seq, data}], cols, rows, close, reason}], unlisted}`: the sessions
with input after `input_seq`, another size or a close (`reason` only with `close`), and in
`unlisted` (left out when empty) the claimed sessions the daemon does not list yet; `busy` (left
out when false) when NetStudio answered without waiting for want of a thread (the daemon polls
again a second later). Input handed out and not acknowledged is not news again for a second.
`POST /terminals/output` `{sessions: [{id, seq, data, state, host_key, host_key_changed}]}`
(`data` base64, numbered from 1, stored once) answers `{sessions: [{id, seq, close, reason}]}`.
The Go test `TestTerminalContract` decodes the recorded payload and result into the daemon types,
unknown keys refused.
