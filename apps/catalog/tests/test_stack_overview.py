"""The Overview tab of the stack page (services/stack_overview.py)."""

from django.test import SimpleTestCase

from apps.catalog.models import Stack
from apps.catalog.services import stack_overview

MEMBERS = [
    {
        "key": "app",
        "template": "linux",
        "image": "reg/app:1",
        "cpu": "2",
        "memory_mb": 2048,
        "env": {"DB_HOST": "${node:db}", "DB_PASSWORD": "${secret:db_password}", "PORT": "80"},
        "volumes": [{"name": "data", "path": "/data"}],
        "forwards": [{"port": 80, "protocol": "tcp", "description": "HTTP"}],
        "files": [],
        "exec": ["echo ${node:db}"],
        "wait_for": ["db"],
        "advanced": {"healthcheck": {"test": ["CMD", "curl", "-f", "http://127.0.0.1"]}},
    },
    {"key": "db", "template": "linux", "icon": "database", "cpu": "1", "memory_mb": 1024},
]


def stack(**more) -> Stack:
    values = {"name": "Demo", "slug": "demo", "web": "app", "members": MEMBERS, "steps": []}
    return Stack(**{**values, **more})


class MemberCardsTests(SimpleTestCase):
    def test_a_card_says_what_a_lab_gets_of_a_member(self) -> None:
        app, db = stack_overview.member_cards(stack())
        self.assertTrue(app["web"])
        self.assertEqual(
            (app["env_count"], app["nodes"], app["secrets"]), (3, ["db"], ["db_password"])
        )
        self.assertEqual(app["health"], "curl -f http://127.0.0.1")
        self.assertEqual((app["wait_for"], app["forwards"][0]["port"]), (["db"], 80))
        self.assertEqual(
            (db["web"], db["image"], db["health"], db["forwards"]), (False, "", "", [])
        )

    def test_totals_tool_and_steps(self) -> None:
        post = {"type": "http", "method": "POST", "path": "/x", "name": "Thing a"}
        steps = [
            {"type": "wait", "name": "Up", "container": "c"},
            post,
            {**post, "name": "Thing b"},
        ]
        got = stack_overview.context(stack(steps=steps))
        self.assertEqual((got["cpu"], got["memory_gb"], got["step_count"]), ("3", "3", 3))
        self.assertEqual(got["tool"]["member"], "app")
        self.assertEqual(got["tool"]["forward"]["port"], 80)
        self.assertEqual([entry["kind"] for entry in got["steps"]], ["step", "group"])

    def test_a_stack_without_a_web_member_or_resources(self) -> None:
        got = stack_overview.context(stack(web="", members=[{"key": "only"}]))
        self.assertIsNone(got["tool"])
        self.assertEqual((got["cpu"], got["memory_gb"]), ("", ""))
