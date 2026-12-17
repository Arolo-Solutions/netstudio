# Fake daemon scenarios

`apps/daemonapi/tests/fakedaemon.py` plays the daemon against the real daemon API and
answers jobs with the results scripted in one of these YAML files, so that a flow runs without
Docker or containerlab.

- `make e2e-fake`: the end-to-end tests (`apps/daemonapi/tests/test_e2e_fake.py`, tag `e2e`)
  start a live NetStudio server and run the scenarios against it. Not part of `make check`.
- By hand, against `make run` (for the UI checks): create a host, copy the token from the
  install command of its page, then

  ```sh
  uv run python apps/daemonapi/tests/fakedaemon.py --server http://127.0.0.1:800<slot> \
      --token nse_... tests/fakedaemon/host-online.yaml
  ```

  `--heartbeat 5` shortens the heartbeat interval; `--daemon-id` and `--secret` skip `enroll`
  for a daemon already enrolled (the fake daemon keeps nothing on disk).
- `host-online.yaml` is also played twice by `HostReinstallTests` (`test_e2e_fake.py`): a
  second daemon enrolls the same host with a "Reinstall daemon" token and the first one gets 401.
- `host-images.yaml`: reports `nginx:1.29-alpine` (image id `sha256:4e4e...4e`) in its
  inventory and answers the push and remove jobs of the host Images tab after a few seconds.

- `lab-lifecycle.yaml`: answers the lab jobs of a lab whose nodes are `spine1` and
  `leaf1` (`apps/operations/tests/test_e2e_labs.py`): the first inspect reports leaf1
  exited (degraded), the third deploy fails with `host port already in use`. Results are shaped as
  `tests/contract/labs.json`.
  Also played by `apps/operations/tests/test_e2e_updates.py`: a start whose router image
  has a fake newer digest in its registry, pulled before the jobs.
- `ui-lifecycle.yaml`: the start of a lab whose nodes are `spine1` and `leaf1`, each
  job a few seconds long so that the lab page shows the steps and the log moving
  (`tests/ui/lifecycle.sh`).

- `lab-drift.yaml`: answers the lab jobs of the same lab, every node running after a
  start (`apps/operations/tests/test_e2e_drift.py`); the test sends the inventories (a node
  exits, a container goes missing, an unmanaged lab). By hand, once the lab is running, an
  `inventory` step listing `leaf1` as `exited` with `netstudio_lab_id` set to the lab id makes
  it degraded (30 s after its last operation).

- `lab-volumes.yaml`: answers the jobs of a one-app lab (`app1`, volumes `data` and
  `logs`, `apps/operations/tests/test_e2e_volumes.py`): start, stop, Clear and a removal on
  save (6 jobs), then 4 s without any call, while the test marks the host offline and asks the
  lab deletion, then the daemon loop runs the deletion.

- `lab-redeploy.yaml`: answers the jobs of the same two-router lab, every node running;
  `config.save` saves `spine1` and fails on `leaf1`, so an Apply now waits for the user
  (`apps/operations/tests/test_e2e_redeploy.py`).

## Format

```yaml
name: host-online
daemon:                    # report sent at enroll, at each heartbeat, and as "report" below
  daemon_version: 0.1.0    # defaults: tests/contract values
  docker_version: 29.0.2
  clab_version: 0.81.1
  facts: {cpu_count: 4, docker_ok: true}
jobs:                     # scripted answer per job type
  host.facts:
    log: [reading facts]  # lines sent to /jobs/<id>/log ("quote: lines with a colon")
    log_batch: 0          # lines per log call, one call every 500 ms (0: all in one call)
    result: report        # "report": the daemon block above
  lab.deploy:             # a list: answers used in order, the last one repeats
    - status: failed
      error: "image ${payload.name} missing"
    - progress: [{step: deploy, percent: 50}]   # sent in heartbeats before the result
      delay: 2                                    # seconds before the result
      result: {lab: "${payload.name}"}
steps:                    # in order, each a one-key mapping
  - enroll: {}                               # needs --token
  - heartbeat: {expect_host_status: online}  # option checks the answer
  - inventory: {images: [], labs: []}        # images, labs, containers, volumes, ports
  - jobs: {count: 2, timeout: 60}            # answer 2 jobs, fail after 60 s
  - no_job: {wait: 3}                        # the queue stays empty 3 s
  - sleep: {seconds: 1}
  - serve: {seconds: 0}                      # daemon loop; 0 = until stopped or revoked
  - expect_revoked: {}                       # the next heartbeat answers 401
```

An answer has `status` (`succeeded` by default, or `failed` with `error`), `result`, `log`,
`log_batch`, `progress` and `delay`. `log_batch: N` posts the log N lines at a time, 500 ms
apart, as the real daemon batches it; by default the whole log goes in one call. `${payload.a.b}` in a string takes the value from the job payload (a
string that is only the placeholder keeps the value's type). A job type with no answer is
failed with "fakedaemon: no scripted answer for <type>", as a daemon that does not know it.
