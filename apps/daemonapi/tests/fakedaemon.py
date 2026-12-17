"""A fake NetStudio daemon that talks to the real daemon API.

It enrolls, heartbeats, long-polls the job queue, claims jobs and answers them with results
scripted in a YAML scenario, so that a whole flow runs without Docker or containerlab. It uses
only HTTP (no Django import): the end-to-end tests drive it against a live server, and it runs
by hand against ``make run`` for the UI checks::

    uv run python apps/daemonapi/tests/fakedaemon.py --server http://127.0.0.1:8002 \\
        --token nse_... tests/fakedaemon/host-online.yaml

Scenario format (``tests/fakedaemon/README.md``)::

    name: host-online
    daemon:                 # versions and facts sent at enroll, heartbeat and host.facts
      daemon_version: 0.1.0
      facts: {cpu_count: 4, docker_ok: true}
    jobs:                  # scripted answer per job type: one answer, or a list used in order
      host.facts:
        log: [reading facts]
        result: report     # "report" sends the daemon report above
    steps:                 # run in order, each a one-key mapping
      - enroll: {}
      - heartbeat: {expect_host_status: online}
      - jobs: {count: 1, timeout: 30}
      - serve: {seconds: 60}
"""

import argparse
import copy
import logging
import math
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import yaml

logger = logging.getLogger("fakedaemon")

#: Report sent when the scenario has no ``daemon`` block (the keys of ``tests/contract``).
DEFAULT_REPORT: dict[str, Any] = {
    "daemon_version": "0.1.0",
    "docker_version": "29.0.2",
    "clab_version": "0.81.1",
    "facts": {
        "cpu_count": 4,
        "cpu_percent": 12.5,
        "memory_total_bytes": 4294967296,
        "memory_free_bytes": 2147483648,
        "disk_total_bytes": 107374182400,
        "disk_free_bytes": 64424509440,
        "kernel": "6.8.12-4-pve",
        "docker_ok": True,
        "destroy_checks_lab_id": True,
    },
}
#: Longest wait of the long-poll accepted by NetStudio.
MAX_WAIT = 25
#: Step names and the keys each one accepts.
STEPS: dict[str, set[str]] = {
    "enroll": set(),
    "heartbeat": {"expect_host_status"},
    "inventory": {"images", "labs", "containers", "volumes", "ports"},
    "jobs": {"count", "timeout"},
    "no_job": {"wait"},
    "sleep": {"seconds"},
    "serve": {"seconds"},
    "expect_revoked": set(),
}
#: Keys of a scripted job answer.
ANSWER_KEYS = {"status", "result", "error", "log", "log_batch", "progress", "delay"}
#: Seconds between two log calls of one job when ``log_batch`` splits its log.
LOG_BATCH_INTERVAL = 0.5
_PLACEHOLDER = re.compile(r"\$\{payload\.([\w.]+)\}")


class ScenarioError(Exception):
    """The scenario file is malformed, or a step did not see what it expects."""


class DaemonRevoked(Exception):
    """NetStudio answered 401: the credential is revoked."""


@dataclass
class Scenario:
    """A parsed scenario: the daemon report, the scripted answers and the steps."""

    name: str
    report: dict[str, Any]
    answers: dict[str, list[dict[str, Any]]]
    steps: list[tuple[str, dict[str, Any]]]


def _mapping(value: Any, what: str) -> dict[str, Any]:
    """Return ``value`` when it is a mapping (None gives an empty one)."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ScenarioError(f"{what} must be a mapping.")
    return value


def parse_scenario(data: Any) -> Scenario:
    """Check the structure of a loaded scenario and return it."""
    data = _mapping(data, "The scenario")
    report = copy.deepcopy(DEFAULT_REPORT)
    report.update(_mapping(data.get("daemon"), "'daemon'"))
    answers: dict[str, list[dict[str, Any]]] = {}
    for job_type, value in _mapping(data.get("jobs"), "'jobs'").items():
        items = value if isinstance(value, list) else [value]
        if not items:
            raise ScenarioError(f"Job type {job_type!r} has an empty list of answers.")
        for item in items:
            answer = _mapping(item, f"An answer of {job_type!r}")
            unknown = set(answer) - ANSWER_KEYS
            if unknown:
                raise ScenarioError(f"Unknown keys {sorted(unknown)} in {job_type!r}.")
            if answer.get("status", "succeeded") not in ("succeeded", "failed"):
                raise ScenarioError(f"'status' of {job_type!r} is succeeded or failed.")
            log = answer.get("log") or []
            if not isinstance(log, list) or not all(isinstance(line, str) for line in log):
                # A YAML line such as [a: b] is a mapping: quote log lines with a colon.
                raise ScenarioError(f"'log' of {job_type!r} must be a list of strings.")
            batch = answer.get("log_batch", 0)
            if isinstance(batch, bool) or not isinstance(batch, int) or batch < 0:
                raise ScenarioError(f"'log_batch' of {job_type!r} is a number of lines.")
        answers[job_type] = items
    steps = []
    raw_steps = data.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ScenarioError("'steps' must be a non-empty list.")
    for raw in raw_steps:
        if isinstance(raw, str):
            raw = {raw: {}}
        if not isinstance(raw, dict) or len(raw) != 1:
            raise ScenarioError(f"A step is one name with its options: {raw!r}.")
        ((name, options),) = raw.items()
        if name not in STEPS:
            raise ScenarioError(f"Unknown step {name!r}; steps are {sorted(STEPS)}.")
        options = _mapping(options, f"Options of {name!r}")
        unknown = set(options) - STEPS[name]
        if unknown:
            raise ScenarioError(f"Unknown options {sorted(unknown)} for step {name!r}.")
        steps.append((name, options))
    return Scenario(str(data.get("name", "scenario")), report, answers, steps)


def load_scenario(path: str | Path) -> Scenario:
    """Read and check the YAML scenario at ``path``."""
    with Path(path).open() as file:
        return parse_scenario(yaml.safe_load(file))


def lookup(data: Any, dotted: str) -> Any:
    """Return the value at ``dotted`` in ``data``, or raise ``ScenarioError``."""
    for part in dotted.split("."):
        if isinstance(data, dict) and part in data:
            data = data[part]
        elif isinstance(data, list) and part.isdigit() and int(part) < len(data):
            data = data[int(part)]
        else:
            raise ScenarioError(f"The job payload has no '{dotted}'.")
    return data


def fill(value: Any, payload: dict[str, Any]) -> Any:
    """Replace ``${payload.a.b}`` in ``value`` with values of the job ``payload``.

    A string that is only a placeholder takes the value with its type (list, number...).
    """
    if isinstance(value, str):
        whole = _PLACEHOLDER.fullmatch(value)
        if whole:
            return copy.deepcopy(lookup(payload, whole.group(1)))
        return _PLACEHOLDER.sub(lambda match: str(lookup(payload, match.group(1))), value)
    if isinstance(value, list):
        return [fill(item, payload) for item in value]
    if isinstance(value, dict):
        return {key: fill(item, payload) for key, item in value.items()}
    return value


@dataclass
class FakeDaemon:
    """One fake daemon: its HTTP client, credential and the scenario it follows.

    ``client`` is an ``httpx.Client`` whose ``base_url`` is the NetStudio server; the tests
    may give one with a WSGI transport. ``token`` is the enrollment token of the host page.
    """

    client: httpx.Client
    scenario: Scenario
    token: str = ""
    daemon_id: int | None = None
    secret: str = ""
    heartbeat_interval: float = 15
    #: When set, replaces the interval NetStudio gives at enrollment.
    fixed_interval: float | None = None
    host_status: str = ""
    #: Ids of the jobs answered, in order.
    handled: list[int] = field(default_factory=list)
    #: Progress of the job being run, sent in the heartbeat.
    running: dict[int, dict[str, Any]] = field(default_factory=dict)
    #: Called with (step name, options) before each step; the tests use it to act in between.
    on_step: Callable[[str, dict[str, Any]], None] | None = None
    _used: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """A fixed interval applies from the start (``--daemon-id`` skips the enrollment)."""
        if self.fixed_interval:
            self.heartbeat_interval = self.fixed_interval

    # HTTP.

    def _call(self, method: str, path: str, body: Any = None, **kwargs) -> httpx.Response:
        """Call ``/daemon/v1/<path>`` with the credential; raise ``DaemonRevoked`` on 401."""
        headers = {}
        if self.daemon_id is not None:
            headers["Authorization"] = f"Bearer {self.daemon_id}.{self.secret}"
        response = self.client.request(
            method, f"/daemon/v1/{path}", json=body, headers=headers, **kwargs
        )
        if response.status_code == 401 and self.daemon_id is not None:
            raise DaemonRevoked(response.json().get("message", "401"))
        if response.status_code >= 400:
            raise ScenarioError(
                f"{method} {path} answered {response.status_code}: {response.text[:500]}"
            )
        return response

    def enroll(self) -> None:
        """Exchange the enrollment token for the credential."""
        if not self.token:
            raise ScenarioError("The enroll step needs an enrollment token (--token).")
        data = self._call("POST", "enroll", {"token": self.token, **self.scenario.report}).json()
        self.daemon_id, self.secret = data["daemon_id"], data["secret"]
        self.heartbeat_interval = self.fixed_interval or data.get(
            "heartbeat_interval", self.heartbeat_interval
        )
        logger.info("Enrolled as daemon %s of host %s", self.daemon_id, data["host"]["name"])

    def heartbeat(self) -> str:
        """Send the report and the progress of the running jobs; return the host status."""
        jobs = [{"id": job_id, "progress": p} for job_id, p in self.running.items()]
        data = self._call("POST", "heartbeat", {**self.scenario.report, "jobs": jobs}).json()
        self.host_status = data["host_status"]
        return self.host_status

    def next_job(self, wait: float) -> dict[str, Any] | None:
        """Long-poll the queue for ``wait`` seconds (rounded up); return the job or None."""
        wait = max(0, min(math.ceil(wait), MAX_WAIT))
        response = self._call("GET", f"jobs/next?wait={wait}", timeout=wait + 30)
        return None if response.status_code == 204 else response.json()

    # Jobs.

    def answer_for(self, job_type: str) -> dict[str, Any]:
        """Return the next scripted answer for ``job_type`` (the last one repeats)."""
        answers = self.scenario.answers.get(job_type)
        if not answers:
            return {"status": "failed", "error": f"fakedaemon: no scripted answer for {job_type}"}
        index = self._used.get(job_type, 0)
        self._used[job_type] = index + 1
        return answers[min(index, len(answers) - 1)]

    def run_job(self, job: dict[str, Any]) -> None:
        """Claim ``job``, send its scripted log and progress, then its result."""
        job_id, payload = job["id"], job.get("payload") or {}
        self._call("POST", f"jobs/{job_id}/claim")
        answer = self.answer_for(job["type"])
        logger.info("Job %s (%s) claimed", job_id, job["type"])
        for progress in answer.get("progress") or []:
            self.running[job_id] = fill(progress, payload)
            self.heartbeat()
        self.send_log(job_id, fill(answer.get("log") or [], payload), answer.get("log_batch", 0))
        if answer.get("delay"):
            time.sleep(float(answer["delay"]))
        result = answer.get("result", {})
        result = copy.deepcopy(self.scenario.report) if result == "report" else result
        body = {"status": answer.get("status", "succeeded"), "result": fill(result, payload)}
        if answer.get("error"):
            body["error"] = str(fill(answer["error"], payload))
        self._call("POST", f"jobs/{job_id}/result", body)
        self.running.pop(job_id, None)
        self.handled.append(job_id)
        logger.info("Job %s %s", job_id, body["status"])

    def send_log(self, job_id: int, lines: list[str], batch: int = 0) -> None:
        """Post ``lines``: in one call, or ``batch`` lines per call every 500 ms.

        Each call carries ``seq``, the number of its first line, as the real daemon does.
        """
        size = batch or len(lines)
        for start in range(0, len(lines), size or 1):
            if start:
                time.sleep(LOG_BATCH_INTERVAL)
            body = {"seq": start + 1, "lines": lines[start : start + size]}
            self._call("POST", f"jobs/{job_id}/log", body)

    # Steps.

    def run(self) -> None:
        """Run every step of the scenario in order."""
        for name, options in self.scenario.steps:
            if self.on_step:
                self.on_step(name, options)
            logger.info("Step %s %s", name, options or "")
            getattr(self, f"step_{name}")(**options)

    def step_enroll(self) -> None:
        """``enroll``: get the credential."""
        self.enroll()

    def step_heartbeat(self, expect_host_status: str = "") -> None:
        """``heartbeat``: one heartbeat; ``expect_host_status`` checks the answer."""
        status = self.heartbeat()
        if expect_host_status and status != expect_host_status:
            raise ScenarioError(f"Host status is {status!r}, expected {expect_host_status!r}.")

    def step_inventory(self, **lists: list[Any]) -> None:
        """``inventory``: send the given lists (``images``, ``labs``...)."""
        self._call("POST", "inventory", lists)

    def step_jobs(self, count: int = 1, timeout: float = 60) -> None:
        """``jobs``: answer ``count`` jobs, heartbeating meanwhile; fail after ``timeout`` s."""
        deadline = time.monotonic() + float(timeout)
        done = 0
        while done < count:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ScenarioError(f"Only {done} of {count} job(s) came within {timeout} s.")
            job = self.next_job(min(remaining, self.heartbeat_interval, MAX_WAIT))
            self.heartbeat()
            if job is not None:
                self.run_job(job)
                done += 1

    def step_no_job(self, wait: int = 0) -> None:
        """``no_job``: the queue stays empty for ``wait`` seconds."""
        job = self.next_job(wait)
        if job is not None:
            raise ScenarioError(f"Expected an empty queue, got job {job['id']} ({job['type']}).")

    def step_sleep(self, seconds: float = 1) -> None:
        """``sleep``: wait without calling NetStudio."""
        time.sleep(float(seconds))

    def step_serve(self, seconds: float = 0) -> None:
        """``serve``: behave like the daemon loop for ``seconds`` (0: until stopped or revoked).

        Heartbeats every ``heartbeat_interval`` and answers every job. A revocation ends the
        step, as it makes the real daemon exit.
        """
        deadline = time.monotonic() + float(seconds) if seconds else None
        last_beat = 0.0
        try:
            while deadline is None or time.monotonic() < deadline:
                if time.monotonic() - last_beat >= self.heartbeat_interval:
                    self.heartbeat()
                    last_beat = time.monotonic()
                wait = self.heartbeat_interval - (time.monotonic() - last_beat)
                if deadline is not None:
                    wait = min(wait, deadline - time.monotonic())
                job = self.next_job(wait)
                if job is not None:
                    self.run_job(job)
        except DaemonRevoked as exc:
            logger.warning("Daemon revoked, stopping: %s", exc)

    def step_expect_revoked(self) -> None:
        """``expect_revoked``: the next heartbeat must answer 401."""
        try:
            self.heartbeat()
        except DaemonRevoked:
            return
        raise ScenarioError("Expected a 401 (revoked daemon), the heartbeat was accepted.")


def main(argv: list[str] | None = None) -> int:
    """Run a scenario against a NetStudio server; return the exit code."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("scenario", help="YAML scenario file")
    parser.add_argument("--server", required=True, help="NetStudio URL, e.g. http://127.0.0.1:8002")
    parser.add_argument("--token", default="", help="enrollment token of the host page")
    parser.add_argument("--daemon-id", type=int, help="daemon id, to skip enroll")
    parser.add_argument("--secret", default="", help="daemon secret, with --daemon-id")
    parser.add_argument("--heartbeat", type=float, help="heartbeat interval in seconds")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s fakedaemon %(message)s")
    try:
        scenario = load_scenario(args.scenario)
        with httpx.Client(base_url=args.server, timeout=60) as client:
            daemon = FakeDaemon(
                client,
                scenario,
                token=args.token,
                daemon_id=args.daemon_id,
                secret=args.secret,
                fixed_interval=args.heartbeat,
            )
            daemon.run()
    except (ScenarioError, DaemonRevoked, httpx.HTTPError, OSError, yaml.YAMLError) as exc:
        logger.error("Scenario failed: %s", exc)
        return 1
    logger.info("Scenario %s passed", scenario.name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
