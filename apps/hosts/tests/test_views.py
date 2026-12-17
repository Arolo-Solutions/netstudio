"""Host pages: list, add host, host page and its actions (HTMX and full page)."""

from django.test import TestCase, override_settings
from django.utils import timezone

from apps.accounts.roles import Role
from apps.core.edition import Edition
from apps.hosts.forms import HostForm
from apps.hosts.models import EnrollmentToken, Host, HostCheck, UnmanagedLab
from apps.hosts.services import active_enrollment_token, hash_secret
from apps.hosts.tests.helpers import HTMX, enroll, make_host, make_user
from apps.hosts.views.common import poll_key

TAB = {**HTMX, "HTTP_HX_TARGET": "tab-content"}

VALID = {
    "name": "lab-host-4",
    "description": "Dell R750, rack B2",
    "address": "lab-host-4.example.com",
    "public_address": "",
    "port_range": "20000-29999",
    "mgmt_pool": "172.23.0.0/16",
    "note": "",
}


class PermissionTests(TestCase):
    """Host pages are for administrators only."""

    @classmethod
    def setUpTestData(cls) -> None:
        """One user per role and a host."""
        cls.admin = make_user("admin")
        cls.others = [make_user("lab", Role.LAB_USER), make_user("viewer", Role.VIEWER)]
        cls.host = make_host()
        pk = cls.host.pk
        cls.urls = [
            "/hosts/",
            "/hosts/new",
            f"/hosts/{pk}/",
            f"/hosts/{pk}/token",
            f"/hosts/{pk}/revoke",
            f"/hosts/{pk}/maintenance",
            f"/hosts/{pk}/delete",
        ]

    def test_other_roles_get_403(self) -> None:
        """Lab users and viewers are refused, on GET and POST, full page and HTMX."""
        for user in self.others:
            self.client.force_login(user)
            for url in self.urls:
                for method in ("get", "post"):
                    for headers in ({}, HTMX):
                        with self.subTest(user=user.username, url=url, method=method):
                            with self.assertLogs("django.request", level="WARNING"):
                                response = getattr(self.client, method)(url, **headers)
                            self.assertEqual(response.status_code, 403)
        self.assertEqual(Host.objects.count(), 1)

    def test_anonymous_goes_to_login(self) -> None:
        """Anonymous users are sent to the login page."""
        response = self.client.get("/hosts/")
        self.assertRedirects(response, "/login/?next=/hosts/", fetch_redirect_response=False)
        response = self.client.get("/hosts/", **HTMX)
        self.assertEqual(response.status_code, 204)
        self.assertIn("/login/", response["HX-Redirect"])

    def test_rail_links_to_hosts(self) -> None:
        """The Hosts entry of the rail is active on the host pages."""
        self.client.force_login(self.admin)
        response = self.client.get("/hosts/")
        self.assertContains(response, 'class="ar-rail__link is-active" href="/hosts/"')


TABLE = {**HTMX, "HTTP_HX_TARGET": "hosts-table"}


@override_settings(DAEMON_MIN_VERSION="0.4.0", DAEMON_LATEST_VERSION="0.4.2")
class HostTableTests(TestCase):
    """The host list as a filterable table."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.admin = make_user("admin")
        cls.a = make_host("host-a")
        cls.b = make_host("host-b")
        cls.c = make_host("host-c")
        for host, version in ((cls.b, "0.70.0"), (cls.c, "0.71.0")):
            enroll(host)
            Host.objects.filter(pk=host.pk).update(clab_version=version)

    def names(self, query: dict) -> list[str]:
        self.client.force_login(self.admin)
        response = self.client.get("/hosts/", query, **TABLE)
        self.assertNotContains(response, "<html")
        return [host.name for host in response.context["hosts"]]

    def test_filters_in_the_headers(self) -> None:
        self.client.force_login(self.admin)
        page = self.client.get("/hosts/", {"clab": "0.71.0"})
        self.assertContains(
            page, 'name="status" value="" class="dashboard-filter" form="hosts-table-filters"'
        )
        self.assertContains(page, 'aria-label="Filter containerlab (filtered)"')
        self.assertEqual([h.name for h in page.context["hosts"]], ["host-c"])

    def test_sort(self) -> None:
        self.assertEqual(self.names({}), ["host-a", "host-b", "host-c"])
        self.assertEqual(self.names({"sort": "-name"}), ["host-c", "host-b", "host-a"])
        self.assertEqual(self.names({"sort": "-clab"}), ["host-c", "host-b", "host-a"])

    def test_combined_and_bad_values(self) -> None:
        self.assertEqual(self.names({"q": "host", "clab": "0.70.0", "sort": "-name"}), ["host-b"])
        bad = {"sort": "x", "page": "-1", "clab": "9", "status": "nope"}
        self.assertEqual(self.names(bad), ["host-a", "host-b", "host-c"])

    def test_pages(self) -> None:
        for number in range(25):
            make_host(f"zz-{number:02d}")
        self.client.force_login(self.admin)
        response = self.client.get("/hosts/", {"q": "-", "sort": "-name"}, **TABLE)
        self.assertContains(response, "Showing 1 to 25 of 28")
        self.assertContains(response, "?q=-&amp;sort=-name&amp;page=2")
        second = self.client.get("/hosts/", {"q": "-", "sort": "-name", "page": 2}, **TABLE)
        self.assertEqual([h.name for h in second.context["hosts"]], ["host-c", "host-b", "host-a"])

    def test_no_match_keeps_the_headers(self) -> None:
        self.client.force_login(self.admin)
        response = self.client.get("/hosts/", {"q": "nothing"}, **TABLE)
        self.assertContains(response, "<thead>")
        self.assertContains(response, 'href="/hosts/">Clear filters</a>')


@override_settings(DAEMON_MIN_VERSION="0.4.0", DAEMON_LATEST_VERSION="0.4.2")
class HostListTests(TestCase):
    """The host list."""

    @classmethod
    def setUpTestData(cls) -> None:
        """A pending host, an online host with an old daemon, and one in maintenance."""
        cls.admin = make_user("admin")
        cls.pending = make_host("lab-host-4")
        cls.online = make_host("lab-host-1")
        enroll(cls.online, daemon_version="0.4.1")
        cls.maint = make_host("lab-host-3", address="10.10.4.23")
        enroll(cls.maint)
        cls.maint.maintenance = True
        cls.maint.save()
        cls.maint.refresh_status()

    def setUp(self) -> None:
        """Sign in as the administrator."""
        self.client.force_login(self.admin)

    def test_full_page(self) -> None:
        """KPIs, rows with status, versions, labs, resources and last seen."""
        response = self.client.get("/hosts/")
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "host/list.html")
        self.assertEqual(
            response.context["counts"],
            {"online": 1, "maintenance": 1, "pending": 1, "offline": 0},
        )
        self.assertContains(response, '<span class="badge--gray">Pending</span>')
        self.assertContains(response, '0.4.1 <span class="badge--amber">Update</span>')
        self.assertContains(response, '<td class="p2-num hs-nowrap">0</td>', count=3)
        self.assertNotContains(response, "∞")
        self.assertContains(response, "No data yet")
        self.assertContains(response, '<span class="k">CPU</span>')
        self.assertContains(response, 'class="ns-w-40"')
        self.assertContains(response, "never")
        self.assertEqual(response["Vary"], "HX-Request, Cookie")

    def test_sorted_by_name_with_the_deployed_labs(self) -> None:
        """Rows by name; the KPI reads the labs deployed across all hosts."""
        response = self.client.get("/hosts/")
        names = [host.name for host in response.context["hosts"]]
        self.assertEqual(names, ["lab-host-1", "lab-host-3", "lab-host-4"])
        self.assertContains(response, '<div class="n">0</div><div class="sub">across all')
        self.assertNotContains(response, "across 3 hosts")
        rows = self.client.get("/hosts/", {"q": "lab-host"}, **TABLE)
        self.assertEqual([h.name for h in rows.context["hosts"]], names)

    def test_htmx_returns_the_rows(self) -> None:
        """The toolbar gets only the table, filtered by search and status."""
        response = self.client.get("/hosts/", {"q": "10.10.4"}, **TABLE)
        self.assertTemplateUsed(response, "host/partials/rows.html")
        self.assertTemplateNotUsed(response, "base.html")
        self.assertEqual([h.name for h in response.context["hosts"]], ["lab-host-3"])
        response = self.client.get("/hosts/", {"status": "pending"}, **TABLE)
        self.assertEqual([h.name for h in response.context["hosts"]], ["lab-host-4"])
        response = self.client.get("/hosts/", {"status": "bogus", "clab": "0.81.1"}, **TABLE)
        self.assertEqual(len(response.context["hosts"]), 2)

    def test_long_address_keeps_its_full_text_in_the_title(self) -> None:
        """The address cell ends in an ellipsis at 1024 px: the full address is in its title."""
        response = self.client.get("/hosts/", {"q": "10.10.4"}, **TABLE)
        self.assertContains(
            response,
            '<div class="p2-desc ns-mono hs-nowrap hs-addr" title="10.10.4.23">10.10.4.23</div>',
            html=True,
        )

    def test_no_match(self) -> None:
        """An empty result says so."""
        response = self.client.get("/hosts/", {"q": "nothing"}, **HTMX)
        self.assertContains(response, "No host matches")


class HostCreateTests(TestCase):
    """Add host."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator."""
        cls.admin = make_user("admin")

    def setUp(self) -> None:
        """Sign in."""
        self.client.force_login(self.admin)

    def test_form(self) -> None:
        """The form shows the two panels with defaults."""
        response = self.client.get("/hosts/new")
        self.assertContains(response, "Save and show install command")
        self.assertContains(response, 'value="20000-29999"')
        self.assertContains(response, 'value="172.20.0.0/16"')
        self.assertContains(response, "<form novalidate")
        self.assertContains(response, "css/hosts.css")

    def test_lab_resources_say_what_to_check(self) -> None:
        """The prefilled lab resources say what to check before keeping them."""
        response = self.client.get("/hosts/new")
        self.assertContains(response, "open in the firewall of the host")
        self.assertContains(response, "must not overlap the networks the labs reach")
        self.assertContains(response, "nor the Docker networks of the host")

    def test_address_error_example_is_neutral(self) -> None:
        """The example of the address error is not one of our host names."""
        response = self.client.post("/hosts/new", {**VALID, "address": "not an address!"})
        error = response.context["form"].errors["address"][0]
        self.assertIn("lab-host-1.example.net", error)
        self.assertNotIn("arolo", error)

    def test_create_then_show_the_install_command_once(self) -> None:
        """Saving creates a pending host and its token; the page shows the command once."""
        response = self.client.post("/hosts/new", VALID)
        host = Host.objects.get()
        self.assertRedirects(response, f"/hosts/{host.pk}/", fetch_redirect_response=False)
        self.assertEqual((host.port_range_start, host.port_range_end), (20000, 29999))
        self.assertEqual(host.status, Host.Status.PENDING)
        page = self.client.get(f"/hosts/{host.pk}/")
        token = page.context["fresh_token"]
        self.assertEqual(active_enrollment_token(host).token_hash, hash_secret(token))
        self.assertContains(page, "Install the daemon")
        self.assertContains(page, f"sudo sh -s -- --token {token}")
        self.assertContains(page, "Host lab-host-4 saved")
        again = self.client.get(f"/hosts/{host.pk}/")
        self.assertNotContains(again, token)
        self.assertContains(again, "The command was shown when its token was generated")

    def test_invalid_form(self) -> None:
        """Errors come back with 422, on the field they concern; nothing is saved."""
        make_host("lab-host-1")
        data = {**VALID, "name": "Lab-Host-1", "port_range": "20000-2999", "mgmt_pool": "x"}
        response = self.client.post("/hosts/new", data)
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "The host was not saved", status_code=422)
        form = response.context["form"]
        self.assertIn("already exists", form.errors["name"][0])
        self.assertIn("greater than the start", form.errors["port_range"][0])
        self.assertIn("CIDR", form.errors["mgmt_pool"][0])
        self.assertContains(response, "is-invalid", status_code=422)
        self.assertEqual(Host.objects.count(), 1)

    def test_dialog_through_htmx(self) -> None:
        """The Hosts page opens Add host as a dialog; the dialog posts through htmx."""
        page = self.client.get("/hosts/")
        self.assertContains(page, 'hx-get="/hosts/new"')
        response = self.client.get("/hosts/new", **HTMX)
        self.assertContains(response, 'id="host-modal"')
        self.assertContains(response, 'hx-post="/hosts/new"')
        self.assertContains(response, 'value="20000-29999"')
        self.assertContains(response, "Lab resources")
        self.assertNotContains(response, "<html")

    @override_settings(EDITION=Edition(max_hosts=1))
    def test_at_the_limit_of_the_edition(self) -> None:
        """One host in Core: no more button, and the dialog and the page refuse a second one."""
        self.assertContains(self.client.get("/hosts/"), "Add host")
        self.client.post("/hosts/new", VALID)
        self.assertNotContains(self.client.get("/hosts/"), "Add host")
        reason = "NetStudio Core manages 1 lab host at most."
        second = {**VALID, "name": "lab-host-5"}
        for method, data in (("get", {}), ("post", second)):
            response = getattr(self.client, method)("/hosts/new", data, **HTMX)
            self.assertEqual(response["HX-Redirect"], "/hosts/")
            self.assertContains(self.client.get("/hosts/"), reason)
        self.assertRedirects(self.client.get("/hosts/new"), "/hosts/")
        self.assertRedirects(self.client.post("/hosts/new", second), "/hosts/")
        self.assertEqual(Host.objects.count(), 1)

    def test_dialog_error_stays_in_the_dialog(self) -> None:
        """A form error comes back as the dialog, with 422."""
        data = {**VALID, "mgmt_pool": "x"}
        response = self.client.post("/hosts/new", data, **HTMX)
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, 'id="host-modal"', status_code=422)
        self.assertContains(response, "The host was not saved", status_code=422)
        self.assertFalse(Host.objects.exists())

    def test_dialog_save_opens_the_host_page(self) -> None:
        """A saved host: its page loads, with the message and the install command."""
        response = self.client.post("/hosts/new", VALID, **HTMX)
        host = Host.objects.get()
        self.assertEqual(response["HX-Redirect"], f"/hosts/{host.pk}/")
        page = self.client.get(f"/hosts/{host.pk}/")
        self.assertContains(page, "Host lab-host-4 saved")
        self.assertContains(page, f"sudo sh -s -- --token {page.context['fresh_token']}")

    def test_port_range_bounds(self) -> None:
        """Ports below 1024 are refused on the port range field."""
        response = self.client.post("/hosts/new", {**VALID, "port_range": "80-2000"})
        self.assertIn("between 1024 and 65535", response.context["form"].errors["port_range"][0])

    def test_address_is_an_fqdn_or_an_ip(self) -> None:
        """A malformed address or public address is refused on its field."""
        for value in ("not an address!", "10.10.4", "-bad.example.com", "a..b"):
            with self.subTest(value=value):
                data = {**VALID, "address": value, "public_address": value}
                response = self.client.post("/hosts/new", data)
                self.assertEqual(response.status_code, 422)
                errors = response.context["form"].errors
                self.assertIn("FQDN or an IP address", errors["address"][0])
                self.assertIn("FQDN or an IP address", errors["public_address"][0])
        for value in ("lab-host-4.example.com", "labhost-dev", "10.10.4.23", "2001:db8::4"):
            with self.subTest(value=value):
                form = HostForm({**VALID, "address": value, "public_address": value})
                self.assertTrue(form.is_valid(), form.errors)
        self.assertFalse(Host.objects.exists())

    def test_name_help_and_error_say_the_same_rule(self) -> None:
        """The help text under Name states the rule the error message gives."""
        rule = "lowercase letters, digits, hyphens and underscores"
        page = self.client.get("/hosts/new")
        self.assertContains(page, f"Unique. {rule.capitalize()}.")
        response = self.client.post("/hosts/new", {**VALID, "name": "Lab Host 1"})
        self.assertEqual(response.context["form"].errors["name"], [f"Use {rule} only."])


@override_settings(DAEMON_MIN_VERSION="0.4.0", DAEMON_LATEST_VERSION="0.4.2")
class HostDetailTests(TestCase):
    """The host page: pending state, summary and tabs."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator, a pending host and an online host with checks."""
        cls.admin = make_user("admin")
        cls.pending = make_host("lab-host-4")
        cls.online = make_host("lab-host-1")
        enroll(cls.online, daemon_version="0.4.1")
        HostCheck.objects.create(
            host=cls.online,
            ok=True,
            summary="Daemon connected",
            facts={"daemon_version": "0.4.1", "cpu_percent": 12, "disk_free_bytes": 5 * 1024**3},
        )

    def setUp(self) -> None:
        """Sign in."""
        self.client.force_login(self.admin)

    def test_pending_without_a_token(self) -> None:
        """A pending host without valid token offers to generate one; it polls every 2 s."""
        response = self.client.get(f"/hosts/{self.pending.pk}/")
        self.assertContains(response, "No valid enrollment token")
        self.assertContains(response, 'hx-trigger="every 2s"')
        self.assertContains(response, "Docker 28 or later")
        self.assertContains(
            response,
            "<code>/dev/kvm</code> for VM-based images (vrnetlab: FortiGate, PAN-OS, N9Kv, C8000V,"
            " OcNOS, RouterOS, generic VM).",
        )
        self.assertContains(response, "<code>20000-29999</code>")
        self.assertNotContains(response, 'role="tablist"')

    def test_pending_offers_edit_and_delete(self) -> None:
        """A pending host has Edit settings and Delete host, not maintenance nor revoke."""
        response = self.client.get(f"/hosts/{self.pending.pk}/")
        self.assertContains(response, 'href="?tab=settings"')
        self.assertContains(response, f'hx-get="/hosts/{self.pending.pk}/delete"')
        self.assertNotContains(response, f"/hosts/{self.pending.pk}/maintenance")
        self.assertNotContains(response, f"/hosts/{self.pending.pk}/revoke")
        modal = self.client.get(f"/hosts/{self.pending.pk}/delete", **HTMX)
        self.assertContains(modal, "Delete the host?")
        host = make_host("lab-host-gone")
        response = self.client.post(f"/hosts/{host.pk}/delete", {"confirm": "lab-host-gone"})
        self.assertRedirects(response, "/hosts/", fetch_redirect_response=False)
        self.assertFalse(Host.objects.filter(pk=host.pk).exists())

    @override_settings(NETSTUDIO_PUBLIC_URL="http://127.0.0.1:8000")
    def test_loopback_url_warning(self) -> None:
        """A loopback public URL gets a warning above the commands; HTTP is named as such."""
        response = self.client.get(f"/hosts/{self.pending.pk}/")
        self.assertContains(response, "Hosts cannot reach 127.0.0.1")
        self.assertContains(response, "Outbound HTTP (development only")
        self.assertContains(response, "Ubuntu 22.04, 24.04 or 26.04")
        daemon = self.client.get(f"/hosts/{self.online.pk}/", {"tab": "daemon"}, **TAB)
        self.assertContains(daemon, "Hosts cannot reach 127.0.0.1")

    @override_settings(NETSTUDIO_PUBLIC_URL="https://netstudio.example.com")
    def test_reachable_url_no_warning(self) -> None:
        """A public URL hosts can reach: no warning, HTTPS in the prerequisites."""
        response = self.client.get(f"/hosts/{self.pending.pk}/")
        self.assertNotContains(response, "Hosts cannot reach")
        self.assertContains(response, "Outbound HTTPS from the host")
        self.assertNotContains(response, "root certificate")

    @override_settings(
        NETSTUDIO_PUBLIC_URL="https://192.0.2.10", DAEMON_CA_CERT="/root/netstudio-ca.crt"
    )
    def test_private_authority(self) -> None:
        """A CA path: a prerequisite names the file; the install and update commands use it."""
        response = self.client.post(f"/hosts/{self.pending.pk}/token")
        page = self.client.get(f"/hosts/{self.pending.pk}/")
        self.assertContains(page, "root certificate of the authority")
        self.assertContains(page, "<code>/root/netstudio-ca.crt</code>")
        self.assertContains(page, "curl -fsSL --cacert /root/netstudio-ca.crt https://")
        self.assertContains(page, "--ca-cert /root/netstudio-ca.crt")
        self.assertIn(response.status_code, (200, 302))
        daemon = self.client.get(f"/hosts/{self.online.pk}/", {"tab": "daemon"}, **TAB)
        self.assertContains(daemon, "--upgrade --ca-cert /root/netstudio-ca.crt")

    def test_container_and_kvm_warnings(self) -> None:
        """An unprivileged LXC host without /dev/kvm gets both callouts; a VM host none."""
        host = make_host("lab-host-lxc")
        enroll(host, virtualization="lxc", user_namespace=True, kvm=False)
        response = self.client.get(f"/hosts/{host.pk}/")
        self.assertContains(response, "This host is a container (lxc)")
        self.assertContains(response, "user namespace")
        self.assertContains(response, "VM-based images cannot run on this host")
        self.assertContains(
            response,
            "(vrnetlab: FortiGate, PAN-OS, N9Kv, C8000V, OcNOS, RouterOS, generic VM) need it",
        )
        vm = make_host("lab-host-vm")
        enroll(vm, virtualization="kvm", user_namespace=False, kvm=True)
        response = self.client.get(f"/hosts/{vm.pk}/")
        self.assertNotContains(response, 'id="host-container"')
        self.assertNotContains(response, 'id="host-no-kvm"')
        # self.online reports none of these facts (an older daemon): no callout either.
        response = self.client.get(f"/hosts/{self.online.pk}/")
        self.assertNotContains(response, 'id="host-container"')
        self.assertNotContains(response, 'id="host-no-kvm"')

    def test_online_summary_and_default_tab(self) -> None:
        """Versions, meters, the update callout, the Overview tab, then the Checks tab."""
        response = self.client.get(f"/hosts/{self.online.pk}/")
        self.assertContains(response, "<code>daemon 0.4.1</code>")
        self.assertContains(response, "CPU · 32 cores")
        self.assertContains(response, "Daemon update available")
        self.assertContains(response, 'hx-trigger="every 15s"')
        self.assertContains(response, "Resource history")
        self.assertEqual(response.context["tab"], "overview")
        response = self.client.get(f"/hosts/{self.online.pk}/", {"tab": "checks"})
        self.assertContains(response, "Daemon connected")
        self.assertContains(response, "5 GB")

    @override_settings(DAEMON_MIN_VERSION="0.1.0", DAEMON_LATEST_VERSION="0.1.0")
    def test_daemon_below_minimum_shows_only_the_error(self) -> None:
        """Below the minimum the host is in error: no "keeps working" update callout."""
        host = make_host("lab-host-old")
        enroll(host, daemon_version="0.0.9")
        self.assertEqual(host.status, Host.Status.ERROR)
        response = self.client.get(f"/hosts/{host.pk}/")
        self.assertContains(response, "The host is in error")
        self.assertContains(response, "Update instructions")
        self.assertNotContains(response, "Daemon update available")
        self.assertNotContains(response, "keeps working until the minimum version is raised")
        daemon = self.client.get(f"/hosts/{host.pk}/", {"tab": "daemon"}, **TAB)
        self.assertContains(daemon, "Below the minimum")
        self.assertContains(daemon, "--upgrade")

    def test_tabs_htmx_and_full_page(self) -> None:
        """A tab click gets the fragment; the same URL opened directly gets the page."""
        url = f"/hosts/{self.online.pk}/"
        for tab, text in (("daemon", "Uninstall the daemon"), ("settings", "Delete host")):
            with self.subTest(tab=tab):
                fragment = self.client.get(url, {"tab": tab}, **TAB)
                self.assertTemplateUsed(fragment, f"host/partials/tab_{tab}.html")
                self.assertTemplateNotUsed(fragment, "base.html")
                self.assertContains(fragment, text)
                page = self.client.get(url, {"tab": tab})
                self.assertTemplateUsed(page, "base.html")
                self.assertContains(page, text)
        self.assertEqual(self.client.get(url, {"tab": "bogus"}).context["tab"], "overview")

    def test_unmanaged_tab(self) -> None:
        """Labs found on the host outside NetStudio, read-only, with the count on the tab."""
        url = f"/hosts/{self.online.pk}/"
        empty = self.client.get(url, {"tab": "unmanaged"}, **TAB)
        self.assertTemplateUsed(empty, "host/partials/tab_unmanaged.html")
        self.assertContains(empty, "No unmanaged lab")
        UnmanagedLab.objects.create(
            host=self.online,
            name="scratch",
            nodes=[
                {"name": "srl1", "container": "clab-scratch-srl1", "state": "running"},
                {"name": "client", "container": "clab-scratch-client", "state": "exited"},
            ],
            network="clab",
            subnet="172.20.20.0/24",
            seen_at=timezone.now(),
        )
        page = self.client.get(url, {"tab": "unmanaged"})
        self.assertContains(
            page, 'Unmanaged <span class="cnt" id="host-unmanaged-count">1</span>', html=False
        )
        self.assertContains(page, "Labs found on the host but not created in NetStudio")
        self.assertContains(page, "scratch")
        self.assertContains(page, "1 running, 2 in all")
        self.assertContains(page, "(srl1, client)")
        self.assertContains(page, "172.20.20.0/24")

    @override_settings(DAEMON_MIN_VERSION="0.1.0", DAEMON_LATEST_VERSION="0.1.0")
    def test_daemon_build_differs(self) -> None:
        """Same version, another build than the one served: update callout with the command."""
        import tempfile
        from pathlib import Path

        from apps.hosts.versions import DIST_VERSION_FILE, _read_served_version

        host = make_host("lab-host-build")
        enroll(host, daemon_version="0.1.0+aaaaaaa")
        with tempfile.TemporaryDirectory() as dist:
            Path(dist, DIST_VERSION_FILE).write_text("0.1.0+bbbbbbb\n")
            with override_settings(DAEMON_DIST_DIR=Path(dist)):
                page = self.client.get(f"/hosts/{host.pk}/")
                daemon = self.client.get(f"/hosts/{host.pk}/", {"tab": "daemon"}, **TAB)
            Path(dist, DIST_VERSION_FILE).write_text("0.1.0+aaaaaaa\n")
            _read_served_version.cache_clear()
            with override_settings(DAEMON_DIST_DIR=Path(dist)):
                same = self.client.get(f"/hosts/{host.pk}/")
        self.assertEqual(host.status, Host.Status.ONLINE, "the build never puts it in error")
        self.assertContains(
            page, "Update available: this daemon build differs from the one NetStudio serves"
        )
        self.assertContains(page, "<code>0.1.0+bbbbbbb</code>")
        self.assertContains(page, "--upgrade")
        self.assertContains(daemon, "Another build is served")
        self.assertContains(daemon, "<dt>Served by NetStudio</dt><dd><code>0.1.0+bbbbbbb</code>")
        self.assertContains(daemon, "Update the daemon")
        self.assertNotContains(same, "this daemon build differs")

    def test_daemon_tab_commands(self) -> None:
        """The update and uninstall commands, and revoke is offered."""
        response = self.client.get(f"/hosts/{self.online.pk}/", {"tab": "daemon"}, **TAB)
        self.assertContains(response, "--upgrade")
        self.assertContains(response, "sudo netstudio-daemon uninstall")
        self.assertContains(response, f'hx-get="/hosts/{self.online.pk}/revoke?tab=daemon"')

    def test_tab_counters_follow_the_inventory(self) -> None:
        """The first inventory arrives after the page was drawn: the poll sends the new counts, so
        the Unmanaged tab does not stay at 0 (the page is not reloaded: the status is the same)."""
        host = self.online
        page = self.client.get(f"/hosts/{host.pk}/")
        self.assertContains(page, '<span class="cnt" id="host-unmanaged-count">0</span>', html=True)
        for name in ("jeje", "multivendor", "stack-test"):
            UnmanagedLab.objects.create(host=host, name=name, seen_at=timezone.now())
        poll = self.client.get(f"/hosts/{host.pk}/status", {"seen": poll_key(host)}, **HTMX)
        self.assertNotIn("HX-Refresh", poll)
        self.assertContains(poll, 'id="host-unmanaged-count" hx-swap-oob="true">3</span>')
        for counter in ("lab", "forward", "volume", "image"):
            self.assertContains(poll, f'id="host-{counter}-count"')
        self.assertContains(poll, 'id="checks-count"')

    def test_unknown_host(self) -> None:
        """404 for a host that does not exist."""
        self.assertEqual(self.client.get("/hosts/999999/").status_code, 404)

    def test_status_poll(self) -> None:
        """The counters of the tabs while the status is unchanged, HX-Refresh once it changed."""
        url = f"/hosts/{self.pending.pk}/status"
        response = self.client.get(url, {"seen": "pending-"}, **HTMX)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("HX-Refresh", response)
        self.assertContains(response, 'id="host-unmanaged-count" hx-swap-oob="true">0</span>')
        enroll(self.pending)
        response = self.client.get(url, {"seen": "pending-"}, **HTMX)
        self.assertEqual(response["HX-Refresh"], "true")
        response = self.client.get(url)
        self.assertRedirects(response, f"/hosts/{self.pending.pk}/", fetch_redirect_response=False)


class HostActionTests(TestCase):
    """Token, revoke, maintenance, edit and delete, through HTMX and full-page POSTs."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator and an online host."""
        cls.admin = make_user("admin")
        cls.host = make_host("lab-host-1")
        cls.credential = enroll(cls.host)

    def setUp(self) -> None:
        """Sign in."""
        self.client.force_login(self.admin)
        self.url = f"/hosts/{self.host.pk}/"

    def test_modals(self) -> None:
        """GET returns the modal for HTMX, and goes back to the host page otherwise."""
        for action in ("token", "revoke", "maintenance", "delete"):
            with self.subTest(action=action):
                response = self.client.get(f"{self.url}{action}", **HTMX)
                self.assertContains(response, 'class="ar-overlay ns-modal"')
                self.assertEqual(response["Vary"], "HX-Request, Cookie")
                response = self.client.get(f"{self.url}{action}")
                self.assertRedirects(response, self.url, fetch_redirect_response=False)

    def test_generate_token_htmx(self) -> None:
        """A new token: HX-Redirect to the Daemon tab, which shows the command once."""
        response = self.client.post(f"{self.url}token", **HTMX)
        self.assertEqual(response["HX-Redirect"], self.url + "?tab=daemon")
        page = self.client.get(self.url, {"tab": "daemon"})
        self.assertContains(page, "Reinstall the daemon", count=1)
        self.assertContains(page, page.context["fresh_token"])
        self.assertContains(page, "Reinstall token generated: run the command on the host")
        self.assertContains(page, "The current daemon keeps working until the new one enrolls")
        self.assertTemplateUsed(page, "host/partials/tab_daemon.html")
        self.assertIsNotNone(active_enrollment_token(self.host))
        # The current daemon is not cut off by the token, only by the new enrollment.
        self.credential.refresh_from_db()
        self.assertIsNone(self.credential.revoked_at)

    def test_reinstall_modal(self) -> None:
        """On a registered host the token action is "Reinstall daemon" and says what is kept."""
        page = self.client.get(self.url, {"tab": "daemon"})
        self.assertContains(page, "<b>Reinstall daemon</b>", html=False)
        modal = self.client.get(f"{self.url}token", **HTMX)
        self.assertContains(modal, "Reinstall the daemon?")
        self.assertContains(modal, "keeps its labs, operations, checks and images")
        self.assertContains(modal, ">Reinstall daemon</button>")

    def test_token_modal_of_a_pending_host(self) -> None:
        """A pending host keeps the plain token wording."""
        pending = make_host("lab-host-2")
        modal = self.client.get(f"/hosts/{pending.pk}/token", **HTMX)
        self.assertContains(modal, "Generate a new enrollment token?")
        self.assertNotContains(modal, "Reinstall")

    def test_generate_token_full_page(self) -> None:
        """Without HTMX: a redirect and the same result."""
        self.client.post(f"{self.url}token")
        response = self.client.post(f"{self.url}token")
        self.assertRedirects(response, self.url + "?tab=daemon", fetch_redirect_response=False)
        self.assertEqual(EnrollmentToken.objects.filter(revoked_at__isnull=True).count(), 1)

    def test_revoke_needs_the_host_name(self) -> None:
        """A wrong name: 422 with the modal (HTMX) or a message (full page); nothing revoked."""
        response = self.client.post(f"{self.url}revoke", {"confirm": "nope"}, **HTMX)
        self.assertEqual(response.status_code, 422)
        self.assertContains(response, "Type the host name exactly", status_code=422)
        response = self.client.post(f"{self.url}revoke", {"confirm": "nope"})
        self.assertRedirects(response, self.url + "?tab=daemon", fetch_redirect_response=False)
        self.credential.refresh_from_db()
        self.assertIsNone(self.credential.revoked_at)

    def test_revoke(self) -> None:
        """The right name revokes the daemon; the page says so."""
        response = self.client.post(f"{self.url}revoke", {"confirm": "lab-host-1"}, **HTMX)
        self.assertEqual(response["HX-Redirect"], self.url + "?tab=daemon")
        self.assertEqual(Host.objects.get().status, Host.Status.OFFLINE)
        page = self.client.get(self.url)
        self.assertContains(page, "Daemon revoked")
        self.assertContains(page, "The daemon was revoked")
        self.assertContains(page, "Daemon tab, Reinstall daemon.")

    def test_daemon_tab_after_revoke(self) -> None:
        """No daemon connected: no up-to-date badge, the last report is dated, Revoke is off."""
        self.client.post(f"{self.url}revoke", {"confirm": "lab-host-1"}, **HTMX)
        page = self.client.get(self.url + "?tab=daemon")
        self.assertContains(page, "Not connected")
        self.assertNotContains(page, "Up to date")
        self.assertContains(page, "(before the revocation)")
        self.assertContains(page, "No daemon credential is active.")
        self.assertNotContains(page, f'hx-get="{self.url}revoke?tab=daemon"')

    def test_maintenance_toggle(self) -> None:
        """The dialog posts the state it asks for: 1 puts the host in maintenance, 0 ends it."""
        modal = self.client.get(f"{self.url}maintenance", **HTMX)
        self.assertContains(modal, '<input type="hidden" name="maintenance" value="1">')
        self.client.post(f"{self.url}maintenance", {"maintenance": "1"}, **HTMX)
        self.assertEqual(Host.objects.get().status, Host.Status.MAINTENANCE)
        page = self.client.get(self.url)
        self.assertContains(page, "This host is in maintenance")
        modal = self.client.get(f"{self.url}maintenance", **HTMX)
        self.assertContains(modal, '<input type="hidden" name="maintenance" value="0">')
        response = self.client.post(f"{self.url}maintenance", {"maintenance": "0"})
        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        self.assertEqual(Host.objects.get().status, Host.Status.ONLINE)

    def test_maintenance_stale_page_does_not_flip_back(self) -> None:
        """Two posts of the same dialog leave the host in maintenance, as two REST calls do;
        a post without the state is refused."""
        self.client.post(f"{self.url}maintenance", {"maintenance": "1"}, **HTMX)
        self.client.post(f"{self.url}maintenance", {"maintenance": "1"}, **HTMX)
        self.assertEqual(Host.objects.get().status, Host.Status.MAINTENANCE)
        response = self.client.post(f"{self.url}maintenance", **HTMX)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Host.objects.get().status, Host.Status.MAINTENANCE)

    def test_maintenance_stays_on_the_tab(self) -> None:
        """The modal opened from a tab posts it back; the page reloads on that tab."""
        modal = self.client.get(f"{self.url}maintenance", {"tab": "settings"}, **HTMX)
        self.assertContains(modal, '<input type="hidden" name="tab" value="settings">')
        on = {"maintenance": "1"}
        response = self.client.post(f"{self.url}maintenance", {**on, "tab": "settings"}, **HTMX)
        self.assertEqual(response["HX-Redirect"], self.url + "?tab=settings")
        response = self.client.post(f"{self.url}maintenance", {**on, "tab": "settings"})
        self.assertRedirects(response, self.url + "?tab=settings", fetch_redirect_response=False)
        response = self.client.post(f"{self.url}maintenance", {**on, "tab": "bogus"}, **HTMX)
        self.assertEqual(response["HX-Redirect"], self.url)
        settings_tab = self.client.get(self.url, {"tab": "settings"}, **TAB)
        self.assertContains(settings_tab, f'hx-get="{self.url}maintenance?tab=settings"')

    def test_edit(self) -> None:
        """Valid settings are saved; invalid ones come back with 422 on the field."""
        data = {**VALID, "name": "lab-host-1", "port_range": "21000-21999"}
        response = self.client.post(f"{self.url}edit", data, **HTMX)
        self.assertEqual(response["HX-Redirect"], self.url + "?tab=settings")
        self.assertEqual(Host.objects.get().port_range_start, 21000)
        response = self.client.post(f"{self.url}edit", {**data, "port_range": "x"}, **HTMX)
        self.assertEqual(response.status_code, 422)
        self.assertTemplateUsed(response, "host/partials/tab_settings.html")
        self.assertTemplateNotUsed(response, "base.html")
        self.assertContains(response, "The settings were not saved", status_code=422)
        response = self.client.post(f"{self.url}edit", {**data, "port_range": "x"})
        self.assertEqual(response.status_code, 422)
        self.assertTemplateUsed(response, "base.html")
        self.assertRedirects(
            self.client.get(f"{self.url}edit"),
            self.url + "?tab=settings",
            fetch_redirect_response=False,
        )

    def test_delete(self) -> None:
        """The right name deletes the host and goes back to the list."""
        response = self.client.post(f"{self.url}delete", {"confirm": "x"}, **HTMX)
        self.assertEqual(response.status_code, 422)
        response = self.client.post(f"{self.url}delete", {"confirm": "lab-host-1"})
        self.assertRedirects(response, "/hosts/", fetch_redirect_response=False)
        self.assertFalse(Host.objects.exists())
