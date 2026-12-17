"""The routers loop of the shipped Maestro: lookups first, no 400 accepted."""

from django.test import SimpleTestCase, TestCase

from apps.catalog.models import Stack
from apps.catalog.services.provision_steps import validate_steps


def loop_of(slug="prelude-maestro") -> dict:
    return next(s for s in Stack.objects.get(slug=slug).steps if s["type"] == "foreach")


class ShippedLoopTests(TestCase):
    def test_lookup_then_create_then_check_for_the_credential_set_and_the_device(self) -> None:
        steps = loop_of()["steps"]
        self.assertEqual(
            [s["name"] for s in steps],
            [
                "Look for the credential set",
                "Credential set of the router (login of the node)",
                "Find the credential set",
                "Look for the device",
                "Device",
                "Check the device is there",
            ],
        )
        look_cs, make_cs, find_cs, look_dev, make_dev, check_dev = steps
        for look, key in ((look_cs, "cs"), (look_dev, "device")):
            self.assertEqual(look["method"], "GET")
            self.assertTrue(look["allow_failure"], "nothing found yet is not an error")
            self.assertEqual(look["keep"][0]["name"], key)
        for make, key in ((make_cs, "cs"), (make_dev, "device")):
            self.assertEqual(make["method"], "POST")
            self.assertEqual(make["skip_if_kept"], key, "an existing one is not created again")
            self.assertNotIn("accept", make, "a 400 is an invalid input: it stops the sequence")
        self.assertIn("${router:netos}", make_dev["body"])
        self.assertEqual(check_dev["keep"][0]["from"], "$[?hostname=${router:name}].id")
        self.assertNotIn(
            "allow_failure", check_dev, "the check must fail when the device is missing"
        )
        self.assertNotIn("allow_failure", find_cs)

    def test_the_loop_validates_with_the_stack_context(self) -> None:
        self.assertEqual(validate_steps(Stack.objects.get(slug="prelude-maestro").steps), [])

    def test_no_other_shipped_stack_changed(self) -> None:
        names = (
            [s.get("name") for s in loop_of("prelude-collector")["steps"]]
            if any(
                s["type"] == "foreach" for s in Stack.objects.get(slug="prelude-collector").steps
            )
            else []
        )
        self.assertNotIn("Look for the device", names)


class HTTPAllowFailureTests(SimpleTestCase):
    def test_http_accepts_allow_failure_and_only_a_boolean(self) -> None:
        step = {"type": "http", "method": "GET", "path": "/x", "allow_failure": True}
        self.assertEqual(validate_steps([step]), [])
        bad = validate_steps([{**step, "allow_failure": "yes"}])
        self.assertTrue(any("allow_failure is true or false" in p for p in bad), bad)
        wait = validate_steps([{"type": "wait", "container": "c", "allow_failure": True}])
        self.assertTrue(wait, "a wait step has no allow_failure")
