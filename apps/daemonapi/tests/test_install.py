"""``/install/``: install script, systemd unit and daemon binaries."""

import hashlib
import shutil
import subprocess
import tempfile
from pathlib import Path

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from apps.daemonapi.views.base import VERSION_HEADER, server_version
from apps.hosts.services import install_command, update_command
from apps.hosts.services.commands import MIN_DOCKER_VERSION


@override_settings(NETSTUDIO_PUBLIC_URL="https://netstudio.example.net/")
class InstallScriptTests(TestCase):
    """``GET /install/daemon.sh``."""

    def get_script(self) -> str:
        """Fetch the script anonymously and return its text."""
        response = self.client.get(reverse("install:script"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/x-shellscript; charset=utf-8")
        self.assertEqual(response[VERSION_HEADER], server_version())
        return response.content.decode()

    def run_script(self, *args: str) -> subprocess.CompletedProcess:
        """Run the served script with ``sh`` and ``args`` (stops before any host change)."""
        with tempfile.NamedTemporaryFile("w", suffix=".sh") as file:
            file.write(self.get_script())
            file.flush()
            return subprocess.run(
                ["sh", file.name, *args], capture_output=True, text=True, timeout=20
            )

    def test_public_with_values_filled_in(self) -> None:
        """No login needed; the address, version and Docker minimum are set, quoted."""
        script = self.get_script()
        self.assertIn("\nSERVER_URL=https://netstudio.example.net\n", script)
        self.assertIn(f"\nSERVER_VERSION={server_version()}\n", script)
        self.assertIn(f"\nMIN_DOCKER_MAJOR={MIN_DOCKER_VERSION}\n", script)
        self.assertNotIn("=__NETSTUDIO", script)
        self.assertNotIn("=__MIN_DOCKER", script)

    @override_settings(NETSTUDIO_PUBLIC_URL="https://x.example.net/a'b$(id)")
    def test_values_are_shell_quoted(self) -> None:
        """A strange address stays one shell word, never a command."""
        self.assertIn("\nSERVER_URL='https://x.example.net/a'\"'\"'b$(id)'\n", self.get_script())

    def test_syntax(self) -> None:
        """The served script parses with ``sh -n``."""
        with tempfile.NamedTemporaryFile("w", suffix=".sh") as file:
            file.write(self.get_script())
            file.flush()
            result = subprocess.run(["sh", "-n", file.name], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_help(self) -> None:
        """``--help`` prints the usage."""
        result = self.run_script("--help")
        self.assertEqual(result.returncode, 0)
        self.assertIn("--token <enrollment token>", result.stdout)

    def test_refuses_without_token(self) -> None:
        """Without ``--token`` nor ``--upgrade`` it stops, pointing at the host page."""
        result = self.run_script()
        self.assertEqual(result.returncode, 1)
        self.assertIn("no enrollment token", result.stderr)

    def test_refuses_token_and_upgrade(self) -> None:
        """``--token`` and ``--upgrade`` together are refused."""
        result = self.run_script("--token", "nse_x", "--upgrade")
        self.assertEqual(result.returncode, 1)
        self.assertIn("not both", result.stderr)

    def test_refuses_unknown_option(self) -> None:
        """An unknown option is refused with the usage."""
        result = self.run_script("--frobnicate")
        self.assertEqual(result.returncode, 1)
        self.assertIn("unknown option --frobnicate", result.stderr)

    def test_commands_of_the_host_page_match_the_options(self) -> None:
        """The install and update commands use options the script knows."""
        script = self.get_script()
        self.assertIn("--token", install_command("nse_x"))
        self.assertIn("--upgrade)", script)
        self.assertIn("--upgrade", update_command())

    def test_template_refuses_to_run(self) -> None:
        """The raw template (placeholders left) refuses to run."""
        source = Path(__file__).resolve().parents[3] / "daemon" / "install" / "daemon.sh"
        result = subprocess.run(
            ["sh", str(source), "--token", "nse_x"], capture_output=True, text=True, timeout=20
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("this is the template of the script", result.stderr)

    def test_post_not_allowed(self) -> None:
        """Only GET."""
        self.assertEqual(self.client.post(reverse("install:script")).status_code, 405)


class InsecureHttpTests(TestCase):
    """The install command asks for ``--insecure-http`` when NetStudio is plain HTTP."""

    @override_settings(NETSTUDIO_PUBLIC_URL="http://10.0.0.5:8001")
    def test_flag_in_command(self) -> None:
        """The command of an http:// server carries the flag the script requires."""
        self.assertIn("--insecure-http", install_command("nse_x"))
        script = self.client.get(reverse("install:script")).content.decode()
        self.assertIn("pass --insecure-http to accept it", script)


class SystemdUnitTests(TestCase):
    """``GET /install/netstudio-daemon.service``."""

    def test_unit(self) -> None:
        """The unit runs the daemon with the installed paths and stops restarting on exit 3."""
        response = self.client.get(reverse("install:unit"))
        self.assertEqual(response.status_code, 200)
        unit = response.content.decode()
        self.assertIn(
            "ExecStart=/usr/local/bin/netstudio-daemon run --config "
            "/etc/netstudio-daemon/config.yaml --state-dir /etc/netstudio-daemon/",
            unit,
        )
        self.assertIn("RestartPreventExitStatus=3", unit)
        self.assertIn("WantedBy=multi-user.target", unit)


class DaemonBinaryTests(TestCase):
    """``GET /install/netstudio-daemon-<os>-<arch>`` and its ``.sha256``."""

    def setUp(self) -> None:
        """A dist folder with the amd64 binary only."""
        self.dist = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dist)
        self.content = b"\x7fELF fake daemon"
        (self.dist / "netstudio-daemon-linux-amd64").write_bytes(self.content)
        settings = override_settings(DAEMON_DIST_DIR=self.dist)
        settings.enable()
        self.addCleanup(settings.disable)

    def test_binary(self) -> None:
        """The binary is served anonymously, as a download."""
        url = reverse("install:binary", kwargs={"os_name": "linux", "arch": "amd64"})
        self.assertEqual(url, "/install/netstudio-daemon-linux-amd64")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), self.content)
        self.assertEqual(response["Content-Type"], "application/octet-stream")
        self.assertEqual(response[VERSION_HEADER], server_version())

    def test_checksum(self) -> None:
        """The ``.sha256`` is a ``sha256sum -c`` line for the binary."""
        response = self.client.get("/install/netstudio-daemon-linux-amd64.sha256")
        self.assertEqual(response.status_code, 200)
        expected = hashlib.sha256(self.content).hexdigest()
        self.assertEqual(response.content.decode(), f"{expected}  netstudio-daemon-linux-amd64\n")

    def test_checksum_follows_a_new_binary(self) -> None:
        """A rebuilt binary gets its own checksum (the cache is keyed on size and time)."""
        self.client.get("/install/netstudio-daemon-linux-amd64.sha256")
        (self.dist / "netstudio-daemon-linux-amd64").write_bytes(b"rebuilt daemon, longer")
        response = self.client.get("/install/netstudio-daemon-linux-amd64.sha256")
        expected = hashlib.sha256(b"rebuilt daemon, longer").hexdigest()
        self.assertTrue(response.content.decode().startswith(expected))

    def test_missing_binary(self) -> None:
        """A supported platform whose binary is not built answers 404."""
        self.assertEqual(self.client.get("/install/netstudio-daemon-linux-arm64").status_code, 404)
        response = self.client.get("/install/netstudio-daemon-linux-arm64.sha256")
        self.assertEqual(response.status_code, 404)

    def test_unsupported_platform(self) -> None:
        """Other platforms answer 404, even if a file of that name exists."""
        (self.dist / "netstudio-daemon-darwin-amd64").write_bytes(b"x")
        for path in ("netstudio-daemon-darwin-amd64", "netstudio-daemon-linux-mips"):
            self.assertEqual(self.client.get(f"/install/{path}").status_code, 404, path)
        self.assertEqual(self.client.get("/install/netstudio-daemon-..-amd64").status_code, 404)


#: The install script template.
DAEMON_SH = Path(__file__).resolve().parents[3] / "daemon" / "install" / "daemon.sh"
#: Engine first, compact (what Docker 29 answers on GET /version).
DOCKER_COMPACT = (
    '{"Platform":{"Name":"Docker Engine - Community"},"Components":[{"Name":"Engine",'
    '"Version":"29.0.2","Details":{"ApiVersion":"1.52","Arch":"amd64"}},{"Name":"containerd",'
    '"Version":"v2.1.4","Details":{"GitCommit":"x"}}],"Version":"29.0.2","ApiVersion":"1.52"}'
)


class DockerVersionParseTests(SimpleTestCase):
    """``docker_engine_version`` of daemon.sh reads the Engine version whatever the layout."""

    def parse(self, body: str) -> str:
        """Run the shell function of the script on ``body``; return what it prints."""
        source = DAEMON_SH.read_text()
        start = source.index("docker_engine_version() {")
        function = source[start : source.index("\n}\n", start) + 3]
        result = subprocess.run(
            ["sh", "-c", f"{function}\ndocker_engine_version"],
            input=body,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_compact(self) -> None:
        """The usual answer."""
        self.assertEqual(self.parse(DOCKER_COMPACT), "29.0.2")

    def test_keys_in_another_order_and_spaces(self) -> None:
        """``Version`` before ``Name``, spaces and new lines (pretty-printed JSON)."""
        body = (
            '{\n  "Components": [\n    {"Details": {"Os": "linux"}, "Version": "28.5.1",\n'
            '     "Name": "Engine"},\n    {"Name": "runc", "Version": "1.3.0"}\n  ],\n'
            '  "Version": "28.5.1"\n}\n'
        )
        self.assertEqual(self.parse(body), "28.5.1")

    def test_engine_not_first(self) -> None:
        """containerd listed before the Engine is not taken for it."""
        body = (
            '{"Components":[{"Name":"containerd","Version":"v2.1.4"},'
            '{"Name":"Engine","Version":"27.3.1"}],"Version":"27.3.1"}'
        )
        self.assertEqual(self.parse(body), "27.3.1")

    def test_no_components(self) -> None:
        """An old daemon without ``Components``: the top-level ``Version``."""
        self.assertEqual(self.parse('{"ApiVersion":"1.41","Version":"20.10.24"}'), "20.10.24")

    def test_unreadable(self) -> None:
        """Nothing to read: an empty line (the script warns that it cannot read it)."""
        self.assertEqual(self.parse("not json"), "")

    def test_curl_checked_before_use(self) -> None:
        """A host without curl gets a clear error before the first curl call."""
        source = DAEMON_SH.read_text()
        check = source.index("command -v curl >/dev/null 2>&1 || die")
        first_use = source.index('docker_json="$(curl')
        self.assertLess(check, first_use)
