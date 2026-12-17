"""Tests of the log filters: secrets and refused requests."""

import io
import logging
import sys
from types import SimpleNamespace

from django.conf import settings
from django.test import SimpleTestCase, TestCase

from apps.accounts.roles import Role
from apps.core.logfilters import ClientErrorFilter, SecretsFilter, redact, request_id
from apps.labs.tests.helpers import make_user
from config.celery import reset_request_id, set_request_id


class RedactTests(SimpleTestCase):
    """``redact`` masks every kind of secret: tokens, passwords, keys, URL user info."""

    def test_authorization_header(self) -> None:
        """Header lines, dict entries and WSGI keys lose their value."""
        cases = {
            "Authorization: Bearer 12.abcDEF": "Authorization: ***",
            "{'Authorization': 'Bearer 12.abc', 'X': 1}": "{'Authorization': '***', 'X': 1}",
            '{"HTTP_AUTHORIZATION": "Basic dXNlcjpwdw=="}': '{"HTTP_AUTHORIZATION": "***"}',
            "proxy-authorization=Token xyz": "proxy-authorization=***",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(redact(text), expected)

    def test_bearer_alone(self) -> None:
        """A bearer credential outside a header is masked too."""
        self.assertEqual(redact("sent Bearer 4.s3cr3t-x to"), "sent Bearer *** to")

    def test_token_query_and_argument(self) -> None:
        """``token=`` parameters and ``--token`` arguments are masked."""
        self.assertEqual(
            redact("GET /x?token=abc&page=2 private_token=zz"),
            "GET /x?token=***&page=2 private_token=***",
        )
        self.assertEqual(
            redact("sudo sh -s -- --token nse_AbC-12_x --insecure-http"),
            "sudo sh -s -- --token *** --insecure-http",
        )
        self.assertEqual(redact("token nse_AbC-12_x expired"), "token nse_*** expired")

    def test_url_userinfo(self) -> None:
        """User info of any URL is masked; the host stays readable."""
        self.assertEqual(
            redact("fatal: https://bob:glpat-xyz@git.example.com/a.git refused"),
            "fatal: https://***@git.example.com/a.git refused",
        )
        self.assertEqual(
            redact("ssh://git@git.example.com:223/a"), "ssh://***@git.example.com:223/a"
        )

    def test_temporary_secret_paths(self) -> None:
        """skopeo auth files and the Git temporary folder are hidden."""
        self.assertEqual(
            redact("skopeo copy --src-authfile /tmp/netstudio-auth-x1/auth.json docker://a"),
            "skopeo copy --src-authfile *** docker://a",
        )
        self.assertEqual(
            redact("open /tmp/ns-git-ab12/key failed"),
            "open *** failed",
        )

    def test_plain_text_kept(self) -> None:
        """A line without a secret is left as is."""
        line = "Host 3 enrolled with token 12, daemon 0.4.2 (lab dc-fabric)"
        self.assertEqual(redact(line), line)


class SecretsFilterTests(SimpleTestCase):
    """``SecretsFilter`` on a handler masks the message, its arguments and the traceback."""

    def setUp(self) -> None:
        """A logger writing through the filter into a string."""
        self.stream = io.StringIO()
        handler = logging.StreamHandler(self.stream)
        handler.addFilter(SecretsFilter())
        handler.setFormatter(logging.Formatter("%(message)s"))
        self.logger = logging.getLogger("tests.secrets")
        self.logger.handlers = [handler]
        self.logger.propagate = False
        self.addCleanup(setattr, self.logger, "handlers", [])

    def test_arguments(self) -> None:
        """A secret passed as an argument is masked in the rendered line."""
        self.logger.warning("call with %s", {"Authorization": "Bearer 1.secret"})
        self.assertEqual(self.stream.getvalue().strip(), "call with {'Authorization': '***'}")

    def test_traceback(self) -> None:
        """A secret in the exception text is masked in the traceback."""
        try:
            raise ValueError("clone https://u:glpat-1@git.example.com/x.git")
        except ValueError:
            self.logger.exception("Git failed")
        output = self.stream.getvalue()
        self.assertIn("ValueError: clone https://***@git.example.com/x.git", output)
        self.assertNotIn("glpat-1", output)

    def test_settings_wire_the_filter(self) -> None:
        """Every handler of ``LOGGING`` carries the filter, runserver lines included."""
        for name, handler in settings.LOGGING["handlers"].items():
            with self.subTest(handler=name):
                self.assertIn("secrets", handler["filters"])
        self.assertIn("django.server", settings.LOGGING["loggers"])
        root = logging.getLogger()
        self.assertTrue(any(isinstance(f, SecretsFilter) for h in root.handlers for f in h.filters))


class ClientErrorFilterTests(TestCase):
    """A refused request is one WARNING line on ``django.request``, without a traceback."""

    def test_403_has_no_traceback(self) -> None:
        """A lab user on an admin page: one line, no ``PermissionDenied`` traceback."""
        self.client.force_login(make_user("bob", Role.LAB_USER))
        logger = logging.getLogger("django.request")
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        logger.addHandler(handler)
        try:
            for url in ("/teams/", "/hosts/", "/images/", "/templates/", "/activity/"):
                self.assertEqual(self.client.get(url).status_code, 403)
        finally:
            logger.removeHandler(handler)
        lines = stream.getvalue().splitlines()
        self.assertEqual(len(lines), 5, lines)
        self.assertTrue(all(line.startswith("WARNING Forbidden") for line in lines), lines)

    def test_server_error_keeps_traceback(self) -> None:
        """A 5xx record keeps its ``exc_info``."""
        try:
            raise RuntimeError("boom")
        except RuntimeError:
            exc_info = sys.exc_info()
        record = logging.LogRecord("django.request", logging.ERROR, "", 0, "x", None, exc_info)
        record.status_code = 500
        self.assertTrue(ClientErrorFilter().filter(record))
        self.assertIsNotNone(record.exc_info)

    def test_settings_wire_the_filter(self) -> None:
        """``django.request`` carries the filter."""
        logger = logging.getLogger("django.request")
        self.assertTrue(any(isinstance(f, ClientErrorFilter) for f in logger.filters))


class TaskRequestIdTests(SimpleTestCase):
    """A Celery task logs under its own id (``config/celery.py``)."""

    def test_task_id_while_the_task_runs(self) -> None:
        """``task_prerun`` sets the first 12 characters of the task id, ``task_postrun`` resets."""
        task = SimpleNamespace(request=SimpleNamespace())
        set_request_id(task_id="0123456789abcdef-task", task=task)
        self.assertEqual(request_id.get(), "0123456789ab")
        reset_request_id(task=task)
        self.assertEqual(request_id.get(), "-")
