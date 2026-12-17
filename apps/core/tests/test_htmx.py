"""Tests of the HTMX helpers (``apps/core/htmx.py``)."""

import json

from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase

from apps.core.htmx import (
    hx_close_modal,
    hx_notify,
    hx_redirect,
    hx_trigger,
    is_htmx,
    page_query,
    vary_on_htmx,
)


class HtmxHelperTests(SimpleTestCase):
    """The helpers read and write the htmx headers."""

    def setUp(self) -> None:
        """Create a request factory."""
        self.factory = RequestFactory()

    def test_page_query(self) -> None:
        """A GET reads its own query; a POST the query of the page it was sent from."""
        self.assertEqual(page_query(self.factory.get("/x", {"q": "a"}))["q"], "a")
        post = self.factory.post(
            "/x/delete", headers={"HX-Current-URL": "http://t/packs/?q=b&stack=c&q=d"}
        )
        query = page_query(post)
        self.assertEqual((query["q"], query["stack"]), ("d", "c"))
        self.assertEqual(dict(page_query(self.factory.post("/x/delete"))), {})

    def test_is_htmx(self) -> None:
        """Only ``HX-Request: true`` outside a history restore counts as HTMX."""
        self.assertFalse(is_htmx(self.factory.get("/")))
        self.assertTrue(is_htmx(self.factory.get("/", headers={"HX-Request": "true"})))
        restore = self.factory.get(
            "/", headers={"HX-Request": "true", "HX-History-Restore-Request": "true"}
        )
        self.assertFalse(is_htmx(restore))

    def test_vary(self) -> None:
        """``vary_on_htmx`` adds ``HX-Request`` to ``Vary``."""
        response = vary_on_htmx(HttpResponse())
        self.assertIn("HX-Request", response["Vary"])

    def test_redirect(self) -> None:
        """``hx_redirect`` sets ``HX-Redirect`` on an empty response."""
        response = hx_redirect("/accounts/login/")
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response["HX-Redirect"], "/accounts/login/")

    def test_trigger_adds_up(self) -> None:
        """Several events end up in one JSON ``HX-Trigger`` header."""
        response = HttpResponse()
        hx_trigger(response, "refresh")
        hx_notify(response, "Lab started")
        hx_close_modal(response, "m-new")
        self.assertEqual(
            json.loads(response["HX-Trigger"]),
            {
                "refresh": None,
                "notify": {"status": "success", "message": "Lab started"},
                "close-modal": {"modal_id": "m-new"},
            },
        )

    def test_trigger_keeps_plain_names(self) -> None:
        """A header set as a plain list of event names is kept."""
        response = HttpResponse()
        response["HX-Trigger"] = "a, b"
        hx_trigger(response, "c", {"x": 1})
        self.assertEqual(json.loads(response["HX-Trigger"]), {"a": None, "b": None, "c": {"x": 1}})

    def test_trigger_after_settle(self) -> None:
        """An event can go in the after-settle header; an unknown header is refused."""
        response = HttpResponse()
        hx_trigger(response, "close-modal", {"modal_id": "*"}, header="HX-Trigger-After-Settle")
        self.assertNotIn("HX-Trigger", response)
        self.assertEqual(
            json.loads(response["HX-Trigger-After-Settle"]), {"close-modal": {"modal_id": "*"}}
        )
        with self.assertRaises(ValueError):
            hx_trigger(response, "x", header="HX-Nope")

    def test_notify_error_and_bad_status(self) -> None:
        """``hx_notify`` accepts the toast kinds of main.js only; close-modal defaults to every
        modal."""
        response = hx_close_modal(hx_notify(HttpResponse(), "Start failed", "error"))
        events = json.loads(response["HX-Trigger"])
        self.assertEqual(events["notify"]["status"], "error")
        self.assertEqual(events["close-modal"], {"modal_id": "*"})
        warning = json.loads(hx_notify(HttpResponse(), "Redeploying", "warning")["HX-Trigger"])
        self.assertEqual(warning["notify"]["status"], "warning")
        sticky = json.loads(hx_notify(HttpResponse(), "Lab started", sticky=True)["HX-Trigger"])
        self.assertEqual(
            sticky["notify"], {"status": "success", "message": "Lab started", "sticky": True}
        )
        for status in ("info", "danger", ""):
            with self.subTest(status=status), self.assertRaises(ValueError):
                hx_notify(HttpResponse(), "x", status)


class FormEndingTests(SimpleTestCase):
    """``end_with_swap``, ``end_with_event`` and ``end_with_reload``: the three endings of a
    form posted from a dialog."""

    def request(self, htmx: bool):
        """A request with a message storage, from htmx or not."""
        from django.contrib.messages.storage.fallback import FallbackStorage

        headers = {"HX-Request": "true"} if htmx else {}
        request = RequestFactory().post("/", headers=headers)
        request.session = {}
        request._messages = FallbackStorage(request)
        return request

    def test_swap(self) -> None:
        """Toast before the swap, the dialog closed after it, Vary set."""
        from apps.core.htmx import end_with_swap

        response = end_with_swap(HttpResponse("<tr>"), "Saved", modal_id="m1")
        self.assertEqual(json.loads(response["HX-Trigger"])["notify"]["message"], "Saved")
        settle = json.loads(response["HX-Trigger-After-Settle"])
        self.assertEqual(settle, {"close-modal": {"modal_id": "m1"}})
        self.assertIn("HX-Request", response["Vary"])

    def test_event(self) -> None:
        """The event first, then the toast, then the dialog closed, in one header."""
        from apps.core.htmx import end_with_event

        response = end_with_event("lab-action", "Stopping", "error")
        events = json.loads(response["HX-Trigger"])
        self.assertEqual(list(events), ["lab-action", "notify", "close-modal"])
        self.assertEqual(events["notify"], {"status": "error", "message": "Stopping"})
        self.assertEqual(response.content, b"")

    def test_reload(self) -> None:
        """A Django message, then HX-Redirect for htmx or a redirect otherwise."""
        from django.contrib.messages import get_messages

        from apps.core.htmx import end_with_reload

        request = self.request(htmx=True)
        response = end_with_reload(request, "/labs/", "Deleted", "warning")
        self.assertEqual(response["HX-Redirect"], "/labs/")
        self.assertEqual([m.message for m in get_messages(request)], ["Deleted"])
        plain = end_with_reload(self.request(htmx=False), "/labs/", "Deleted")
        self.assertEqual((plain.status_code, plain["Location"]), (302, "/labs/"))
        with self.assertRaises(ValueError):
            end_with_reload(request, "/", "x", "info")
