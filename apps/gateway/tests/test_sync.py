"""Gateway routes from the database: routes, snippet, Caddy reload, triggers."""

import tempfile
import time
from pathlib import Path
from unittest import mock

import httpx
from django.core.cache import cache
from django.test import TestCase, override_settings

from apps.gateway.models import GatewayState
from apps.gateway.services.sync import collect_routes, sync_gateway
from apps.labs.models import Lab, PortForward
from apps.labs.tests.helpers import make_host, make_lab, make_node, make_user
from apps.labs.tests.topology_data import make_templates

DOMAIN = "netstudio.example.com"
DEPLOYED = PortForward.Status.DEPLOYED
QUEUED = "gateway:sync-queued"
SNIPPET = "routes.caddy"


class GatewayFixture(TestCase):
    """A running lab with a web app on two ports and SSH, a stopped lab with a web app."""

    @classmethod
    def setUpTestData(cls) -> None:
        """Lab 1 running (Maestro https 4060 + http 8080, SSH 22), lab 2 stopped."""
        templates = make_templates()
        cls.owner = make_user("owner")
        cls.host = make_host(public_address="lab-host-1.example.com")
        cls.lab = make_lab(cls.owner, cls.host, "atlantic", state=Lab.State.RUNNING)
        cls.maestro = make_node(cls.lab, templates["linux"], "Atlantic-Maestro")
        cls.stopped = make_lab(cls.owner, cls.host, "parked", state=Lab.State.STOPPED)
        parked = make_node(cls.stopped, templates["linux"], "maestro")
        cls.https = cls.rule(cls.lab, cls.maestro, 4060, 20019, web="https")
        cls.http = cls.rule(cls.lab, cls.maestro, 8080, 20020, web="http")
        cls.ssh = cls.rule(cls.lab, cls.maestro, 22, 20021)
        cls.rule(cls.stopped, parked, 4060, 20030, web="https")

    @staticmethod
    def rule(lab, node, node_port, host_port, web="none", status=DEPLOYED) -> PortForward:
        """A stored forward."""
        return PortForward.objects.create(
            lab=lab, node=node, node_port=node_port, host_port=host_port, web=web, status=status
        )


class CollectRoutesTests(GatewayFixture):
    """Deployed (or pending removal) TCP web forwards of running or degraded labs only."""

    def hosts(self) -> list[str]:
        """The route hosts, sorted."""
        return sorted(route.host for route in collect_routes(DOMAIN))

    def test_web_forwards_of_a_running_lab(self):
        """The two web ports of the running lab; SSH and the stopped lab have none."""
        self.assertEqual(
            set(self.hosts()),
            {
                f"atlantic-maestro-8080-{self.lab.pk}.{DOMAIN}",
                f"atlantic-maestro-{self.lab.pk}.{DOMAIN}",
            },
        )

    def test_the_route_targets_the_address_shown_for_the_forward(self):
        """The public address of the host and the host port."""
        route = next(r for r in collect_routes(DOMAIN) if r.target.startswith("https"))
        self.assertEqual(route.target, "https://lab-host-1.example.com:20019")

    def test_the_lowest_web_port_keeps_the_short_name(self):
        """Port 80 below 4060: it takes ``<node>-<lab>``."""
        PortForward.objects.filter(pk=self.http.pk).update(node_port=80)
        self.assertIn(f"atlantic-maestro-{self.lab.pk}.{DOMAIN}", self.hosts())
        self.assertIn(f"atlantic-maestro-4060-{self.lab.pk}.{DOMAIN}", self.hosts())

    def test_a_degraded_lab_keeps_its_routes(self):
        """Degraded: some nodes are down, the others answer."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.DEGRADED)
        self.assertEqual(len(self.hosts()), 2)

    def test_a_paused_or_stopped_lab_has_none(self):
        """Its containers do not answer."""
        for state in (Lab.State.PAUSED, Lab.State.STOPPED):
            Lab.objects.filter(pk=self.lab.pk).update(state=state)
            self.assertEqual(self.hosts(), [])

    def test_a_forward_pending_removal_keeps_its_route_until_the_redeploy(self):
        """Its host port stays open until then."""
        PortForward.objects.filter(pk=self.http.pk).update(status=PortForward.Status.PENDING_REMOVE)
        self.assertEqual(len(self.hosts()), 2)

    def test_names_that_meet_never_give_two_routes(self):
        """Nodes ``Atlantic-Maestro`` and ``atlantic-maestro``: one takes the ported name."""
        lower = make_node(self.lab, self.maestro.template, "atlantic-maestro")
        self.rule(self.lab, lower, 4060, 20040, web="https")
        hosts = self.hosts()
        self.assertEqual(len(hosts), len(set(hosts)))
        self.assertEqual(len(hosts), 3)
        self.assertIn(f"atlantic-maestro-4060-{self.lab.pk}.{DOMAIN}", hosts)

    def test_a_second_port_never_takes_the_short_name_of_another_node(self):
        """Short names first, whatever the node order."""
        web = make_node(self.lab, self.maestro.template, "web")
        self.rule(self.lab, web, 80, 20051, web="http")
        self.rule(self.lab, web, 8443, 20052, web="https")
        other = make_node(self.lab, self.maestro.template, "web-8443")
        self.rule(self.lab, other, 443, 20050, web="https")
        routes = {route.host: route.target for route in collect_routes(DOMAIN)}
        self.assertEqual(
            routes[f"web-8443-{self.lab.pk}.{DOMAIN}"], "https://lab-host-1.example.com:20050"
        )

    def test_a_name_still_taken_gets_no_route(self):
        """Logged, and never two routes with the same name."""
        lower = make_node(self.lab, self.maestro.template, "atlantic-maestro")
        self.rule(self.lab, lower, 8080, 20041, web="https")
        with self.assertLogs("apps.gateway.services.sync", "WARNING"):
            hosts = self.hosts()
        self.assertEqual(len(hosts), len(set(hosts)))

    def test_a_udp_forward_is_never_routed(self):
        """Even with ``web`` set in the database."""
        PortForward.objects.create(
            lab=self.lab,
            node=self.maestro,
            node_port=8081,
            protocol="udp",
            host_port=20060,
            web="http",
            status=DEPLOYED,
        )
        self.assertEqual(len(self.hosts()), 2)

    def test_a_pending_forward_is_not_routed(self):
        """Its host port opens at the next start or Apply now."""
        PortForward.objects.filter(pk=self.http.pk).update(status=PortForward.Status.PENDING_ADD)
        self.assertEqual(self.hosts(), [f"atlantic-maestro-{self.lab.pk}.{DOMAIN}"])


class SyncGatewayTests(GatewayFixture):
    """The snippet is written atomically when it changes, then Caddy loads it."""

    def setUp(self) -> None:
        """A temporary config folder and a main Caddyfile per test; the admin API mocked."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.caddyfile = self.folder / "Caddyfile"
        self.caddyfile.write_text("import /etc/caddy/gateway/*.caddy\n")
        settings_ctx = override_settings(
            GATEWAY_DOMAIN=DOMAIN,
            GATEWAY_CONFIG_DIR=self.folder / "gateway",
            GATEWAY_CADDY_ADMIN="http://caddy:2019",
            GATEWAY_CADDYFILE=self.caddyfile,
        )
        settings_ctx.enable()
        self.addCleanup(settings_ctx.disable)
        patcher = mock.patch("apps.gateway.services.sync.httpx.post")
        self.post = patcher.start()
        self.addCleanup(patcher.stop)
        self.post.return_value = httpx.Response(200)

    def snippet(self) -> str:
        """The written snippet."""
        return (self.folder / "gateway" / SNIPPET).read_text()

    def test_off_without_a_domain(self):
        """Nothing written, Caddy not called."""
        with override_settings(GATEWAY_DOMAIN=""):
            self.assertEqual(sync_gateway().state, "off")
        self.assertFalse((self.folder / "gateway").exists())
        self.post.assert_not_called()

    def test_writes_the_snippet_and_has_caddy_load_it(self):
        """The two sites, the main Caddyfile posted to /load, the state recorded."""
        result = sync_gateway()
        self.assertEqual((result.state, result.routes, result.generation), ("written", 2, 1))
        self.assertIn(f"atlantic-maestro-{self.lab.pk}.{DOMAIN} {{", self.snippet())
        self.post.assert_called_once()
        url, kwargs = self.post.call_args.args[0], self.post.call_args.kwargs
        self.assertEqual(url, "http://caddy:2019/load")
        self.assertEqual(kwargs["content"], self.caddyfile.read_bytes())
        self.assertEqual(kwargs["headers"], {"Content-Type": "text/caddyfile"})
        state = GatewayState.objects.get()
        self.assertEqual((state.generation, len(state.hosts), state.last_error), (1, 2, ""))
        self.assertEqual(
            list((self.folder / "gateway").iterdir()), [self.folder / "gateway" / SNIPPET]
        )

    def test_the_same_content_is_neither_written_nor_loaded_again(self):
        """An unchanged sync touches nothing."""
        sync_gateway()
        mtime = (self.folder / "gateway" / SNIPPET).stat().st_mtime_ns
        result = sync_gateway()
        self.assertEqual((result.state, result.routes, result.generation), ("unchanged", 2, 1))
        self.assertEqual((self.folder / "gateway" / SNIPPET).stat().st_mtime_ns, mtime)
        self.assertEqual(self.post.call_count, 1)

    def test_a_change_writes_and_loads_a_new_generation(self):
        """The lab stops: no site left."""
        sync_gateway()
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        result = sync_gateway()
        self.assertEqual((result.state, result.routes, result.generation), ("written", 0, 2))
        self.assertNotIn("{", self.snippet())
        self.assertEqual(GatewayState.objects.get().hosts, [])

    def test_a_refused_snippet_is_rolled_back(self):
        """Caddy answers 400: the previous snippet comes back, the error is kept."""
        sync_gateway()
        before = self.snippet()
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        self.post.return_value = httpx.Response(400, text='{"error":"unexpected EOF"}')
        with self.assertLogs("apps.gateway.services.sync", "ERROR"):
            result = sync_gateway()
        self.assertEqual((result.state, result.generation), ("failed", 1))
        self.assertEqual(self.snippet(), before)
        state = GatewayState.objects.get()
        self.assertIn("unexpected EOF", state.last_error)
        self.assertEqual(len(state.hosts), 2)

    def test_caddy_unreachable_on_the_first_write_leaves_no_file(self):
        """No previous snippet: the new one goes, the next sync tries again."""
        self.post.side_effect = httpx.ConnectError("refused")
        with self.assertLogs("apps.gateway.services.sync", "ERROR"):
            self.assertEqual(sync_gateway().state, "failed")
        self.assertFalse((self.folder / "gateway" / SNIPPET).exists())
        self.post.side_effect = None
        self.assertEqual(sync_gateway().state, "written")
        self.assertEqual(GatewayState.objects.get().last_error, "")

    def test_no_admin_api_writes_without_reloading(self):
        """A dev clone without Caddy: the snippet only."""
        with override_settings(GATEWAY_CADDY_ADMIN=""):
            self.assertEqual(sync_gateway().state, "written")
        self.post.assert_not_called()

    def test_the_file_is_readable_by_caddy(self):
        """0644 whatever the umask of the worker."""
        import os

        old = os.umask(0o077)
        try:
            sync_gateway()
        finally:
            os.umask(old)
        self.assertEqual((self.folder / "gateway" / SNIPPET).stat().st_mode & 0o777, 0o644)

    def test_the_state_lists_the_names_sorted(self):
        """``GatewayState.hosts`` in name order."""
        zeta = make_node(self.lab, self.maestro.template, "zeta")
        self.rule(self.lab, zeta, 80, 20061, web="http")
        alpha = make_node(self.lab, self.maestro.template, "alpha")
        self.rule(self.lab, alpha, 80, 20062, web="http")
        sync_gateway()
        hosts = GatewayState.objects.get().hosts
        self.assertEqual(hosts, sorted(hosts))
        self.assertEqual(len(hosts), 4)

    def test_a_missing_state_row_is_made_again(self):
        """A flush or a restore removed it."""
        GatewayState.objects.all().delete()
        self.assertEqual(sync_gateway().state, "written")


@override_settings(
    GATEWAY_DOMAIN=DOMAIN,
    # A cache of this process: with CACHE_URL (Redis) the parallel tests would share the key.
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
)
class TriggerTests(GatewayFixture):
    """A change that alters a route queues one sync, ~2 s after the commit."""

    def setUp(self) -> None:
        """No sync queued; the task is not really sent."""
        cache.delete(QUEUED)
        self.addCleanup(cache.delete, QUEUED)
        patcher = mock.patch("apps.gateway.tasks.sync_gateway.apply_async")
        self.apply_async = patcher.start()
        self.addCleanup(patcher.stop)

    def assert_queued(self, change) -> None:
        """``change`` queues exactly one sync after its commit."""
        with self.captureOnCommitCallbacks(execute=True):
            change()
        self.apply_async.assert_called_once_with(countdown=2)

    def test_a_forward_saved(self):
        """A web value changed."""

        def change():
            self.http.web = "https"
            self.http.save()

        self.assert_queued(change)

    def test_a_forward_deleted(self):
        """A forward removed."""
        self.assert_queued(self.ssh.delete)

    def test_a_node_renamed(self):
        """The name of a route follows the node."""

        def change():
            self.maestro.name = "maestro"
            self.maestro.save(update_fields=["name"])

        self.assert_queued(change)

    def test_a_lab_state_change(self):
        """``Lab.transition_to`` sends ``lab_state_changed``."""
        self.assert_queued(lambda: self.lab.transition_to(Lab.State.STOPPING, reason="test"))

    def test_forwards_settled_by_a_deployment_result(self):
        """The signal a deployment result sends."""
        from apps.labs.signals import forwards_settled

        self.assert_queued(lambda: forwards_settled.send(sender=Lab, lab=self.lab))

    def test_forwards_settled_after_a_stop(self):
        """``settle_stopped`` sends it."""
        from apps.labs.services.forwards import settle_stopped

        PortForward.objects.filter(pk=self.ssh.pk).update(status=PortForward.Status.PENDING_ADD)
        self.assert_queued(lambda: settle_stopped(self.lab))

    def test_saves_limited_to_watched_fields(self):
        """``update_fields`` naming one field the gateway reads queues a sync."""
        saves = [
            lambda: self.https.save(update_fields=["status"]),
            lambda: self.host.save(update_fields=["address"]),
            lambda: self.host.save(update_fields=["public_address"]),
            lambda: self.lab.save(update_fields=["host"]),
        ]
        for save in saves:
            cache.delete(QUEUED)
            self.apply_async.reset_mock()
            with self.subTest(save=save), self.captureOnCommitCallbacks(execute=True):
                save()
            self.apply_async.assert_called_once_with(countdown=2)

    def test_what_the_routes_do_not_read_queues_nothing(self):
        """A heartbeat, a sign-in, a share: no access check any more."""
        from apps.labs.models import LabShare

        reader = make_user("reader")
        with self.captureOnCommitCallbacks(execute=True):
            self.host.save(update_fields=["updated_at"])
            reader.save(update_fields=["last_login"])
            reader.save()
            LabShare.objects.create(lab=self.lab, user=reader, access="read")
            self.lab.save(update_fields=["everyone_access"])
            self.maestro.save(update_fields=["cpu"])
        self.apply_async.assert_not_called()

    def test_many_changes_queue_one_sync(self):
        """One sync per burst (the cache key)."""

        def change():
            for rule in (self.http, self.https, self.ssh):
                rule.save()

        self.assert_queued(change)

    def test_a_broker_down_does_not_break_the_change(self):
        """Best effort: logged, the key freed."""
        self.apply_async.side_effect = ConnectionError("broker down")
        logs = self.assertLogs("apps.gateway.tasks", "ERROR")
        with logs, self.captureOnCommitCallbacks(execute=True):
            self.ssh.save()
        self.assertIsNone(cache.get(QUEUED))

    def test_nothing_is_queued_when_the_gateway_is_off(self):
        """No domain: no sync."""
        with override_settings(GATEWAY_DOMAIN=""), self.captureOnCommitCallbacks(execute=True):
            self.ssh.save()
        self.apply_async.assert_not_called()

    def test_a_key_the_task_never_freed_ends_with_the_debounce(self):
        """A cache the worker does not share (no CACHE_URL): the next change is queued."""
        with self.captureOnCommitCallbacks(execute=True):
            self.ssh.save()
        later = time.time() + 3
        with (
            mock.patch("django.core.cache.backends.locmem.time.time", return_value=later),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.ssh.save()
        self.assertEqual(self.apply_async.call_count, 2)

    def test_the_task_frees_the_queue_for_the_next_change(self):
        """A change after the task started queues another sync."""
        from apps.gateway.services.sync import SyncResult
        from apps.gateway.tasks import sync_gateway as task

        with self.captureOnCommitCallbacks(execute=True):
            self.ssh.save()
        with mock.patch("apps.gateway.tasks.services_sync", return_value=SyncResult("off")):
            task()
        with self.captureOnCommitCallbacks(execute=True):
            self.ssh.save()
        self.assertEqual(self.apply_async.call_count, 2)


class SyncSafetyTests(SyncGatewayTests):
    """Review of G2b: injection, what Caddy really loaded, off, errors (gateway-g2b-r1)."""

    def test_a_host_address_that_could_break_the_caddyfile_gives_no_route(self):
        """A brace or a newline never reaches the snippet; the other routes stay."""
        self.host.public_address = "fe80::1%x} {\nrespond hi"
        self.host.save()
        with self.assertLogs("apps.gateway.services.sync", "WARNING"):
            result = sync_gateway()
        self.assertEqual((result.state, result.routes), ("written", 0))
        self.assertNotIn("respond", self.snippet())

    def test_a_reload_lost_after_the_write_is_done_again(self):
        """The file holds the text but Caddy never accepted it: loaded again."""
        sync_gateway()
        GatewayState.objects.filter(pk=1).update(loaded_digest="")
        self.assertEqual(sync_gateway().state, "written")
        self.assertEqual(self.post.call_count, 2)

    def test_a_changed_main_caddyfile_is_loaded_at_the_next_sync(self):
        """The routes are the same but the Caddyfile changed (an upgrade): Caddy loads it
        (production 2026-11-25, the catch-all removal waited for a manual reload)."""
        sync_gateway()
        self.caddyfile.write_text("# new front\nimport /etc/caddy/gateway/*.caddy\n")
        self.assertEqual(sync_gateway().state, "written")
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(self.post.call_args.kwargs["content"], self.caddyfile.read_bytes())
        self.assertEqual(sync_gateway().state, "unchanged")
        self.assertEqual(self.post.call_count, 2)

    def test_any_reload_error_rolls_back(self):
        """Not only a refusal: an unexpected error puts the previous snippet back."""
        sync_gateway()
        before = self.snippet()
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        self.post.side_effect = httpx.InvalidURL("bad")
        with self.assertLogs("apps.gateway.services.sync", "ERROR"):
            self.assertEqual(sync_gateway().state, "failed")
        self.assertEqual(self.snippet(), before)

    def test_a_snippet_that_cannot_be_written_fails_with_the_reason(self):
        """A folder not writable or full: ``failed`` with the error kept, Caddy not called."""
        with (
            mock.patch("apps.gateway.services.sync._write", side_effect=PermissionError("denied")),
            self.assertLogs("apps.gateway.services.sync", "ERROR"),
        ):
            self.assertEqual(sync_gateway().state, "failed")
        self.post.assert_not_called()
        error = GatewayState.objects.get().last_error
        self.assertIn("Routes snippet not written", error)
        self.assertIn("denied", error)

    def test_a_snippet_that_cannot_be_read_fails_with_the_reason(self):
        """The previous snippet unreadable: ``failed``, nothing written."""
        sync_gateway()
        with (
            mock.patch.object(Path, "read_text", side_effect=PermissionError("denied")),
            self.assertLogs("apps.gateway.services.sync", "ERROR"),
        ):
            self.assertEqual(sync_gateway().state, "failed")
        self.assertIn("Routes snippet not readable", GatewayState.objects.get().last_error)

    def test_a_rollback_that_cannot_be_written_keeps_the_reload_error(self):
        """Caddy refuses, then the previous snippet cannot be put back: Caddy's reason stays."""
        from apps.gateway.services import sync

        sync_gateway()
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        self.post.return_value = httpx.Response(400, text="unexpected EOF")
        write = sync._write
        calls = []

        def once(path, text):
            calls.append(text)
            if len(calls) > 1:
                raise OSError("disk full")
            write(path, text)

        with (
            mock.patch("apps.gateway.services.sync._write", side_effect=once),
            self.assertLogs("apps.gateway.services.sync", "ERROR") as logs,
        ):
            self.assertEqual(sync_gateway().state, "failed")
        self.assertIn("unexpected EOF", GatewayState.objects.get().last_error)
        self.assertIn("disk full", "\n".join(logs.output))

    def test_an_unreadable_caddyfile_says_so(self):
        """The error names the Caddyfile, not Caddy."""
        self.caddyfile.unlink()
        with self.assertLogs("apps.gateway.services.sync", "ERROR"):
            sync_gateway()
        self.assertIn("Main Caddyfile not readable", GatewayState.objects.get().last_error)

    def test_the_error_is_cleared_once_loaded(self):
        """A later sync that loads clears ``last_error``."""
        self.post.return_value = httpx.Response(400, text="no")
        with self.assertLogs("apps.gateway.services.sync", "ERROR"):
            sync_gateway()
        self.post.return_value = httpx.Response(200)
        self.assertEqual(sync_gateway().state, "written")
        self.assertEqual(GatewayState.objects.get().last_error, "")

    def test_turning_the_gateway_off_empties_caddy(self):
        """No domain any more: an empty snippet is loaded, the old names go."""
        sync_gateway()
        with override_settings(GATEWAY_DOMAIN=""):
            self.assertEqual(sync_gateway().state, "off")
            self.assertNotIn("{", self.snippet())
            self.assertEqual(sync_gateway().state, "off")
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(GatewayState.objects.get().hosts, [])

    def test_a_domain_that_is_not_a_dns_name_keeps_the_gateway_off(self):
        """``GATEWAY_DOMAIN`` with a space or a brace: nothing written."""
        with (
            override_settings(GATEWAY_DOMAIN="bad domain{"),
            self.assertLogs("apps.gateway.services.sync", "ERROR"),
        ):
            self.assertEqual(sync_gateway().state, "off")
        self.post.assert_not_called()


class DeleteTriggerTests(TriggerTests):
    """Deleting what a route depends on queues a sync."""

    def test_a_node_deleted(self):
        """Its forwards go with it."""
        self.assert_queued(self.maestro.delete)

    def test_a_lab_deleted(self):
        """Its nodes and forwards go with it."""
        self.assert_queued(self.stopped.delete)


class RetryTests(TestCase):
    """A failed load is tried again a minute later."""

    def test_a_failed_sync_retries(self):
        """``self.retry`` with the delay; a done sync does not."""
        from celery.exceptions import Retry

        from apps.gateway.services.sync import SyncResult
        from apps.gateway.tasks import RETRY_DELAY
        from apps.gateway.tasks import sync_gateway as task

        with (
            mock.patch("apps.gateway.tasks.services_sync", return_value=SyncResult("failed")),
            mock.patch.object(task, "retry", side_effect=Retry()) as retry,
            self.assertRaises(Retry),
        ):
            task()
        retry.assert_called_once_with(countdown=RETRY_DELAY)
        with mock.patch("apps.gateway.tasks.services_sync", return_value=SyncResult("written")):
            self.assertEqual(task()["state"], "written")
