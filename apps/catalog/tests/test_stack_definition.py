"""Unit tests of the stack definition: ``parse_definition``, pure."""

from django.test import SimpleTestCase

from apps.catalog.services.stack_definition import parse_definition, placeholder_problem

VALID = """
web: collector
login: {username: admin, password: "@rolo!Pass246"}
secrets: [db_password]
members:
  collector:
    template: linux
    image: registry.example.com/prelude/prelude-collector:v1
    env:
      COLLECTOR_DB_HOST: "${node:db}"
      COLLECTOR_DB_PASSWORD: "${secret:db_password}"
      COLLECTOR_PORT: 4030
      NAME: "${instance} in ${lab}"
    volumes: {data: /app/storage}
    forwards: ["4030/tcp HTTPS"]
    files: {/etc/collector/extra.yml: "db: ${node:db}"}
    wait_for: [db]
    advanced: {sysctls: {net.ipv4.ping_group_range: "0 65534"}}
    cpu: 2
    memory_mb: 2048
  db:
    template: linux
    image: postgres:18-alpine
    env: {POSTGRES_PASSWORD: "${secret:db_password}"}
    volumes: {pgdata: /var/lib/postgresql}
    advanced:
      healthcheck: {test: ["CMD-SHELL", "pg_isready"], interval: 5, retries: 10}
"""


def errors_of(text: str) -> list[str]:
    """Return the errors of ``text``."""
    return parse_definition(text).errors


class IconTests(SimpleTestCase):
    """The ``icon`` of a member: none by default, one of server, database, pc."""

    def test_icon_defaults_to_none_and_is_kept(self) -> None:
        """No icon is stored as an empty string; a known one is kept."""
        plain = parse_definition(VALID).definition["members"]
        self.assertEqual([m["icon"] for m in plain], ["", ""])
        text = VALID.replace(
            "  db:\n    template: linux\n", "  db:\n    template: linux\n    icon: database\n"
        )
        members = parse_definition(text).definition["members"]
        self.assertEqual([m["icon"] for m in members], ["", "database"])

    def test_unknown_icon(self) -> None:
        """An icon outside the list is an error on its member."""
        text = VALID.replace(
            "  db:\n    template: linux\n", "  db:\n    template: linux\n    icon: cloud\n"
        )
        self.assertEqual(
            errors_of(text), ["members.db.icon: expected one of server, database, pc."]
        )


class ParseTests(SimpleTestCase):
    """A valid definition is stored parsed, in the order of the text."""

    def test_valid_definition(self) -> None:
        """Members, forwards, volumes, files, defaults and the top-level keys."""
        checked = parse_definition(VALID)
        self.assertEqual(checked.errors, [])
        parsed = checked.definition
        self.assertEqual(parsed["web"], "collector")
        self.assertEqual(parsed["login"], {"username": "admin", "password": "@rolo!Pass246"})
        self.assertEqual(parsed["secrets"], ["db_password"])
        collector, db = parsed["members"]
        self.assertEqual((collector["key"], db["key"]), ("collector", "db"))
        self.assertEqual(collector["env"]["COLLECTOR_PORT"], "4030")
        self.assertEqual(
            collector["forwards"], [{"port": 4030, "protocol": "tcp", "description": "HTTPS"}]
        )
        self.assertEqual(collector["volumes"], [{"name": "data", "path": "/app/storage"}])
        self.assertEqual(collector["files"][0]["name"], "extra.yml")
        self.assertEqual(collector["wait_for"], ["db"])
        self.assertEqual((collector["cpu"], collector["memory_mb"]), ("2", 2048))
        self.assertEqual((db["cpu"], db["memory_mb"], db["mgmt"]), (None, None, True))

    def test_not_yaml_or_not_a_map(self) -> None:
        """Text that is not a YAML map is refused with one message."""
        self.assertIn("Not valid YAML", errors_of("members: [")[0])
        self.assertIn("Expected a YAML map", errors_of("- a\n- b")[0])

    def test_members_required(self) -> None:
        """A stack has at least one member."""
        self.assertIn("members: expected a map", errors_of("web: x")[0])


class RefusedTests(SimpleTestCase):
    """What a definition cannot hold: refused at save."""

    def assert_refused(self, text: str, fragment: str) -> None:
        """``text`` has an error containing ``fragment``."""
        errors = errors_of(text)
        self.assertTrue(any(fragment in error for error in errors), errors)

    def test_unknown_keys(self) -> None:
        """Unknown top-level and member keys."""
        self.assert_refused("networks: {}\nmembers: {a: {template: linux}}", "networks: not a")
        self.assert_refused("members: {a: {template: linux, ports: [80]}}", "a.ports: not a member")

    def test_member_name(self) -> None:
        """A member name is a node name part, lower case."""
        self.assert_refused("members: {Db_1: {template: linux}}", "not a valid member name")

    def test_template_required(self) -> None:
        """Each member names its template."""
        self.assert_refused("members: {a: {image: x}}", "a.template")

    def test_unknown_placeholders(self) -> None:
        """Only node, secret, instance and lab placeholders, on members and secrets declared."""
        base = "secrets: [pw]\nmembers: {a: {template: linux, env: {X: '%s'}}}"
        self.assert_refused(base % "${node:b}", "b is not a member")
        self.assert_refused(base % "${secret:other}", "other is not a secret")
        self.assert_refused(base % "${HOME}", "is not a placeholder")
        self.assertEqual(errors_of(base % "${node:a}-${secret:pw}-${lab}"), [])

    def test_placeholders_in_exec_and_files(self) -> None:
        """Exec commands, entrypoint, cmd and file contents are checked too."""
        self.assert_refused("members: {a: {template: linux, exec: ['echo ${x}']}}", "exec[0]")
        self.assert_refused("members: {a: {template: linux, cmd: 'run ${y}'}}", "a.cmd")
        self.assert_refused("members: {a: {template: linux, files: {/f: '${z}'}}}", "a.files./f")

    def test_advanced_allow_list(self) -> None:
        """The Advanced keys of a node only: host keys and own-field keys are refused."""
        self.assert_refused(
            "members: {a: {template: linux, advanced: {privileged: true}}}", "access to the host"
        )
        self.assert_refused(
            "members: {a: {template: linux, advanced: {binds: ['/:/host']}}}", "access to the host"
        )
        self.assert_refused(
            "members: {a: {template: linux, advanced: {image: x}}}", "set it in its own field"
        )
        self.assert_refused(
            "members: {a: {template: linux, advanced: {labels: {netstudio.lab: '1'}}}}",
            "netstudio.lab cannot be set",
        )

    def test_wait_for_needs_a_healthcheck(self) -> None:
        """``wait_for`` waits for ``healthy``: the target needs a healthcheck."""
        text = "members: {a: {template: linux, wait_for: [b]}, b: {template: linux}}"
        self.assert_refused(text, "b has no healthcheck")
        self.assert_refused("members: {a: {template: linux, wait_for: [a]}}", "itself")
        self.assert_refused("members: {a: {template: linux, wait_for: [c]}}", "c is not a member")

    def test_web_member(self) -> None:
        """``web`` is a member with a port forward."""
        self.assert_refused("web: b\nmembers: {a: {template: linux}}", "web: b is not a member")
        self.assert_refused("web: a\nmembers: {a: {template: linux}}", "has no port forward")

    def test_forwards_volumes_files(self) -> None:
        """Bad port forwards, volumes and files."""
        self.assert_refused("members: {a: {template: linux, forwards: ['http']}}", "port/protocol")
        self.assert_refused(
            "members: {a: {template: linux, forwards: ['70000/tcp']}}", "not a port"
        )
        self.assert_refused("members: {a: {template: linux, volumes: {d: data}}}", "mount path")
        self.assert_refused("members: {a: {template: linux, files: {rel: x}}}", "absolute file")
        self.assert_refused(
            "members: {a: {template: linux, mgmt: false, forwards: ['80/tcp']}}",
            "off the management network",
        )

    def test_resources(self) -> None:
        """CPU and memory in the node ranges."""
        self.assert_refused("members: {a: {template: linux, cpu: 0}}", "a.cpu")
        self.assert_refused("members: {a: {template: linux, memory_mb: 1}}", "a.memory_mb")

    def test_secrets(self) -> None:
        """Secret names are lower case, listed once."""
        self.assert_refused("secrets: [Bad]\nmembers: {a: {template: linux}}", "not a valid name")
        self.assert_refused("secrets: [a, a]\nmembers: {a: {template: linux}}", "listed twice")


class PlaceholderTests(SimpleTestCase):
    """``placeholder_problem`` alone."""

    def test_problems(self) -> None:
        """Known forms pass, others say why."""
        self.assertEqual(placeholder_problem("instance", [], []), "")
        self.assertEqual(placeholder_problem("node:db", ["db"], []), "")
        self.assertIn("not a member", placeholder_problem("node:", ["db"], []))
        self.assertIn("not a placeholder", placeholder_problem("env:X", [], []))
