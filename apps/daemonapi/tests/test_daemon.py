"""Enrollment, authentication, heartbeat and inventory."""

from datetime import timedelta
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone

from apps.daemonapi.services import inventory as inventory_service
from apps.daemonapi.services.reports import CHECK_EVERY
from apps.daemonapi.tests.helpers import REPORT, bearer, get, post
from apps.daemonapi.views.base import MIN_DAEMON_HEADER, VERSION_HEADER
from apps.hosts.models import DaemonCredential, Host, HostCheck
from apps.hosts.services import hash_secret, issue_enrollment_token, revoke_daemon, set_maintenance
from apps.hosts.tests.helpers import enroll, make_host
from apps.operations.models import Job
from apps.operations.services import claim_job, request_host_facts


class EnrollTests(TestCase):
    """``POST /enroll``."""

    def setUp(self) -> None:
        """A pending host with its token."""
        self.host = make_host()
        self.token, self.row = issue_enrollment_token(self.host)

    def enroll(self, token: str | None = None, **extra):
        """Enroll with ``token`` (the host's by default)."""
        return post(self.client, "enroll", {"token": token or self.token, **REPORT, **extra})

    def test_enroll(self) -> None:
        """The token gives a credential; the host is online with its report and a check."""
        response = self.enroll()
        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertEqual(body["daemon_id"], self.host.pk)
        self.assertEqual(body["host"], {"id": self.host.pk, "name": self.host.name})
        self.assertEqual(body["heartbeat_interval"], 15)
        credential = DaemonCredential.objects.get(host=self.host)
        self.assertEqual(credential.secret_hash, hash_secret(body["secret"]))
        self.row.refresh_from_db()
        self.assertIsNotNone(self.row.used_at)
        self.host.refresh_from_db()
        self.assertEqual(self.host.status, Host.Status.ONLINE)
        self.assertEqual(self.host.daemon_version, "0.1.0")
        self.assertEqual(self.host.facts["cpu_count"], 32)
        self.assertEqual(HostCheck.objects.filter(host=self.host).count(), 1)
        self.assertIn(VERSION_HEADER, response.headers)
        self.assertEqual(response.headers[MIN_DAEMON_HEADER], "0.1.0")

    def test_token_is_one_time(self) -> None:
        """A used token is refused."""
        self.enroll()
        response = self.enroll()
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["code"], "token_invalid")

    def test_expired_revoked_and_unknown_tokens(self) -> None:
        """Expired, replaced or unknown tokens are refused, and nothing is issued."""
        self.row.expires_at = timezone.now() - timedelta(seconds=1)
        self.row.save()
        self.assertEqual(self.enroll().status_code, 401)
        old = self.token
        self.token, _ = issue_enrollment_token(self.host)
        self.assertEqual(self.enroll(old).status_code, 401)
        self.assertEqual(self.enroll("nse_unknown").status_code, 401)
        self.assertFalse(DaemonCredential.objects.exists())

    def test_reinstall_after_revoke(self) -> None:
        """A revoked host enrolls again with a new token: new secret, online again."""
        first = self.enroll().json()["secret"]
        self.host.refresh_from_db()
        revoke_daemon(self.host)
        self.token, _ = issue_enrollment_token(self.host)
        second = self.enroll().json()["secret"]
        self.assertNotEqual(first, second)
        self.host.refresh_from_db()
        self.assertEqual(self.host.status, Host.Status.ONLINE)
        self.assertIsNone(self.host.daemon_credential.revoked_at)

    def test_reinstall_keeps_the_host(self) -> None:
        """Reinstall daemon: same host, history kept, old daemon cut.

        The old daemon keeps working while the token waits; the new enrollment revokes it.
        """
        old_secret = self.enroll().json()["secret"]
        old_header = {"Authorization": f"Bearer {self.host.pk}.{old_secret}"}
        request_host_facts(self.host)
        check = HostCheck.objects.get(host=self.host)
        self.token, _ = issue_enrollment_token(self.host)
        response = self.client.get("/daemon/v1/jobs/next?wait=0", headers=old_header)
        self.assertEqual(response.status_code, 200)
        body = self.enroll().json()
        self.assertEqual(body["daemon_id"], self.host.pk)
        self.assertEqual(Host.objects.count(), 1)
        self.assertEqual(DaemonCredential.objects.filter(host=self.host).count(), 1)
        response = self.client.get("/daemon/v1/jobs/next?wait=0", headers=old_header)
        self.assertEqual(response.status_code, 401)
        new_header = {"Authorization": f"Bearer {self.host.pk}.{body['secret']}"}
        response = self.client.get("/daemon/v1/jobs/next?wait=0", headers=new_header)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["type"], "host.facts")
        self.assertTrue(HostCheck.objects.filter(pk=check.pk, host=self.host).exists())
        self.assertEqual(Job.objects.filter(host=self.host).count(), 1)
        self.host.refresh_from_db()
        self.assertEqual(self.host.status, Host.Status.ONLINE)

    def test_bad_bodies(self) -> None:
        """Missing token or version, wrong types: 400 with the reason."""
        cases = [
            ({**REPORT}, "'token' is required."),
            ({"token": self.token}, "'daemon_version' is required."),
            ({"token": self.token, **REPORT, "facts": []}, "'facts' must be an object."),
            ({"token": 3, **REPORT}, "'token' must be a string."),
        ]
        for body, message in cases:
            with self.subTest(message=message):
                response = post(self.client, "enroll", body)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json(), {"code": "bad_request", "message": message})
        response = self.client.post("/daemon/v1/enroll", "[1]", content_type="application/json")
        self.assertEqual(response.json()["message"], "The body must be a JSON object.")

    def test_unknown_facts_are_dropped(self) -> None:
        """Only the facts keys of the contract are kept."""
        self.enroll(facts={"kernel": "6.8", "password": "x"})
        self.host.refresh_from_db()
        self.assertEqual(self.host.facts, {"kernel": "6.8"})

    def test_get_is_not_allowed(self) -> None:
        """Wrong method: 405, with the version headers."""
        response = self.client.get("/daemon/v1/enroll")
        self.assertEqual(response.status_code, 405)
        self.assertIn(VERSION_HEADER, response.headers)


class AuthTests(TestCase):
    """The Bearer credential."""

    def setUp(self) -> None:
        """An enrolled host."""
        self.host = make_host()
        self.credential = enroll(self.host)

    def test_refused(self) -> None:
        """Missing, malformed, wrong or revoked credentials answer 401 with the headers."""
        pk = self.host.pk
        headers = [
            {},
            {"Authorization": "Basic abc"},
            {"Authorization": "Bearer nothing"},
            {"Authorization": f"Bearer {pk}."},
            {"Authorization": f"Bearer {pk}.wrong"},
            {"Authorization": f"Bearer {pk + 1}.secret-{pk}"},
            # A non-ASCII digit passes str.isdigit() but not int(): 401, not 500.
            {"Authorization": "Bearer \u00b2.secret"},
            # Past the 4300-digit limit of int(), and past a bigint: 401, not 500.
            {"Authorization": f"Bearer {'9' * 5000}.secret"},
            {"Authorization": f"Bearer {2**63}.secret"},
        ]
        for header in headers:
            with self.subTest(header=str(header)[:60]):
                response = self.client.get("/daemon/v1/jobs/next?wait=0", headers=header)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.json()["code"], "unauthorized")
                self.assertIn(VERSION_HEADER, response.headers)

    def test_unexpected_error(self) -> None:
        """An unexpected exception answers JSON 500 with the version headers, and is logged."""
        with (
            mock.patch("apps.daemonapi.views.jobs.next_job", side_effect=RuntimeError("boom")),
            self.assertLogs("apps.daemonapi.views.base", "ERROR") as logs,
        ):
            response = get(self.client, "jobs/next?wait=0", self.host)
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json()["code"], "server_error")
        self.assertIn(response["X-Request-ID"], response.json()["message"])
        self.assertIn(VERSION_HEADER, response.headers)
        self.assertIn(MIN_DAEMON_HEADER, response.headers)
        self.assertIn("RuntimeError: boom", logs.output[0])

    def test_revoked(self) -> None:
        """After a revoke every call answers 401."""
        self.assertEqual(get(self.client, "jobs/next?wait=0", self.host).status_code, 204)
        revoke_daemon(self.host)
        self.assertEqual(get(self.client, "jobs/next?wait=0", self.host).status_code, 401)
        self.assertEqual(post(self.client, "heartbeat", REPORT, self.host).status_code, 401)

    def test_last_used_is_throttled(self) -> None:
        """``last_used_at`` is written at most once a minute."""
        DaemonCredential.objects.filter(pk=self.credential.pk).update(last_used_at=None)
        get(self.client, "jobs/next?wait=0", self.host)
        self.credential.refresh_from_db()
        first = self.credential.last_used_at
        self.assertIsNotNone(first)
        get(self.client, "jobs/next?wait=0", self.host)
        self.credential.refresh_from_db()
        self.assertEqual(self.credential.last_used_at, first)


class HeartbeatTests(TestCase):
    """``POST /heartbeat``."""

    def setUp(self) -> None:
        """An enrolled host, last seen 10 minutes ago."""
        self.host = make_host()
        enroll(self.host, seen=timezone.now() - timedelta(minutes=10))
        self.host.refresh_status()
        HostCheck.objects.all().delete()

    def beat(self, **extra):
        """Send a heartbeat."""
        return post(self.client, "heartbeat", {**REPORT, **extra}, self.host)

    def test_heartbeat_updates_the_host(self) -> None:
        """Versions, facts, last seen and status follow the report."""
        self.assertEqual(self.host.status, Host.Status.OFFLINE)
        response = self.beat()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"host_status": "online"})
        self.host.refresh_from_db()
        self.assertEqual(self.host.docker_version, "29.0.2")
        self.assertLess(timezone.now() - self.host.last_seen_at, timedelta(seconds=5))

    def test_heartbeat_stores_the_job_types(self) -> None:
        """``job_types`` says what the daemon handles; an older daemon sends none."""
        self.beat(job_types=["host.facts", "daemon.upgrade", "host.facts"])
        self.host.refresh_from_db()
        self.assertEqual(self.host.daemon_job_types, ["daemon.upgrade", "host.facts"])
        self.assertTrue(self.host.daemon_self_updates)
        self.beat()
        self.host.refresh_from_db()
        self.assertEqual(self.host.daemon_job_types, [])
        self.assertEqual(self.beat(job_types="daemon.upgrade").status_code, 400)

    def test_ended_job_is_named_in_the_answer(self) -> None:
        """A running job NetStudio no longer holds comes back in ``cancel_jobs``."""
        job = request_host_facts(self.host).jobs.get()
        claim_job(self.host, job.pk)
        self.assertNotIn("cancel_jobs", self.beat(jobs=[{"id": job.pk, "progress": {}}]).json())
        Job.objects.filter(pk=job.pk).update(status=Job.Status.FAILED)
        answer = self.beat(jobs=[{"id": job.pk, "progress": {}}, {"id": 9999, "progress": {}}])
        self.assertEqual(answer.json()["cancel_jobs"], [job.pk, 9999])

    def test_broken_docker_puts_the_host_in_error(self) -> None:
        """``docker_ok`` false: error, with the daemon's message."""
        facts = {**REPORT["facts"], "docker_ok": False, "docker_error": "no socket"}
        self.assertEqual(self.beat(facts=facts).json(), {"host_status": "error"})
        self.host.refresh_from_db()
        self.assertEqual(self.host.error_message, "no socket")
        check = HostCheck.objects.get()
        self.assertEqual((check.ok, check.summary), (False, "no socket"))

    def test_isolation_that_cannot_work_puts_the_host_in_error(self) -> None:
        """``isolation_ok`` false: error with the daemon's reason; a later fix brings it back."""
        why = "lab isolation cannot be enforced: no DROP rule"
        facts = {**REPORT["facts"], "isolation_ok": False, "isolation_error": why}
        self.assertEqual(self.beat(facts=facts).json(), {"host_status": "error"})
        self.host.refresh_from_db()
        self.assertTrue(self.host.error_message.startswith("Lab isolation cannot be enforced"))
        self.assertEqual(self.host.facts["isolation_error"], why)
        facts = {**REPORT["facts"], "isolation_ok": True}
        self.assertEqual(self.beat(facts=facts).json(), {"host_status": "online"})
        self.assertEqual(HostCheck.objects.count(), 2, "the change of isolation is a new check")

    def test_virtualization_facts_are_kept(self) -> None:
        """The container and /dev/kvm facts are stored; they warn only, the host stays online."""
        facts = {**REPORT["facts"], "virtualization": "lxc", "user_namespace": True, "kvm": False}
        self.assertEqual(self.beat(facts=facts).json(), {"host_status": "online"})
        self.host.refresh_from_db()
        self.assertTrue(self.host.host_facts.in_container)
        self.assertTrue(self.host.host_facts.no_kvm)

    def test_destroy_check_is_kept(self) -> None:
        """A daemon that checks the lab id of a destroy says so; an older one does not."""
        self.beat()
        self.host.refresh_from_db()
        self.assertFalse(self.host.host_facts.destroy_checks_lab_id)
        self.beat(facts={**REPORT["facts"], "destroy_checks_lab_id": True})
        self.host.refresh_from_db()
        self.assertTrue(self.host.host_facts.destroy_checks_lab_id)

    def test_maintenance_is_kept(self) -> None:
        """A heartbeat does not end maintenance."""
        set_maintenance(self.host, True)
        self.assertEqual(self.beat().json(), {"host_status": "maintenance"})

    @override_settings(DAEMON_MIN_VERSION="0.2.0")
    def test_old_daemon(self) -> None:
        """A daemon below the minimum version puts the host in error."""
        response = self.beat()
        self.assertEqual(response.json(), {"host_status": "error"})
        self.assertEqual(response.headers[MIN_DAEMON_HEADER], "0.2.0")

    def test_checks_on_change_and_every_hour(self) -> None:
        """A check is kept when something changes, and once an hour otherwise."""
        self.beat()
        self.beat(facts={**REPORT["facts"], "cpu_percent": 99})
        self.assertEqual(HostCheck.objects.count(), 1)
        self.beat(docker_version="29.1.0")
        self.assertEqual(HostCheck.objects.count(), 2)
        HostCheck.objects.update(created_at=timezone.now() - CHECK_EVERY)
        self.beat(docker_version="29.1.0")
        self.assertEqual(HostCheck.objects.count(), 3)
        latest = HostCheck.objects.order_by("-created_at").first()
        self.assertEqual(latest.facts["docker_version"], "29.1.0")
        self.assertEqual(latest.facts["daemon_version"], "0.1.0")

    def test_running_jobs(self) -> None:
        """The progress of the held jobs is stored."""
        job = request_host_facts(self.host).jobs.get()
        claim_job(self.host, job.pk)
        response = self.beat(jobs=[{"id": job.pk, "progress": {"percent": 30}}])
        self.assertEqual(response.status_code, 200)
        job.refresh_from_db()
        self.assertEqual((job.status, job.progress), (Job.Status.RUNNING, {"percent": 30}))

    def test_bad_jobs(self) -> None:
        """Malformed ``jobs``: 400."""
        for jobs, message in [
            ({}, "'jobs' must be a list."),
            ([1], "Each item of 'jobs' must be an object."),
            ([{"id": "3"}], "A job id must be a positive integer."),
            ([{"id": 3, "progress": 5}], "'progress' must be an object."),
        ]:
            with self.subTest(jobs=jobs):
                response = self.beat(jobs=jobs)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["message"], message)

    def test_versions_left_out_are_cleared(self) -> None:
        """A heartbeat without Docker and containerlab versions clears them (contract README)."""
        self.beat()
        response = post(self.client, "heartbeat", {"daemon_version": "0.1.0"}, self.host)
        self.assertEqual(response.status_code, 200)
        self.host.refresh_from_db()
        self.assertEqual((self.host.docker_version, self.host.clab_version), ("", ""))

    def test_long_versions_are_cut(self) -> None:
        """Versions are cut to the field size."""
        self.beat(daemon_version="1" * 50)
        self.host.refresh_from_db()
        self.assertEqual(len(self.host.daemon_version), 32)


class InventoryTests(TestCase):
    """``POST /inventory``: read and handed to the registered consumers."""

    def setUp(self) -> None:
        """An enrolled host."""
        self.host = make_host()
        enroll(self.host)

    def test_inventory_reaches_the_consumers(self) -> None:
        """Every consumer gets the host and the lists; missing lists are empty."""
        seen = []
        with mock.patch.object(inventory_service, "_consumers", []):
            inventory_service.inventory_consumer(lambda host, inv: seen.append((host, inv)))
            response = post(self.client, "inventory", {"images": [{"reference": "a:1"}]}, self.host)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(seen[0][0], self.host)
        self.assertEqual(seen[0][1]["images"], [{"reference": "a:1"}])
        self.assertEqual(seen[0][1]["volumes"], [])

    def test_bad_inventory(self) -> None:
        """A part that is not a list: 400."""
        response = post(self.client, "inventory", {"labs": "demo"}, self.host)
        self.assertEqual(response.status_code, 400)

    def test_needs_the_credential(self) -> None:
        """No credential: 401; with it, an empty body is an empty inventory."""
        self.assertEqual(post(self.client, "inventory", {}).status_code, 401)
        response = self.client.post(
            "/daemon/v1/inventory", "", content_type="application/json", headers=bearer(self.host)
        )
        self.assertEqual(response.status_code, 202)
