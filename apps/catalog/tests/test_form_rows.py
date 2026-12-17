"""Rows added and removed in place: one mechanism for the template form and the stack form.

``static/js/form-rows.js`` copies a ``<template>`` the server wrote; the buttons say which one,
where it goes and its index. These tests read the markup the pages send.
"""

import re

from django.test import TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.catalog.tests.helpers import make_template
from apps.catalog.tests.images.factories import make_user
from apps.catalog.tests.test_stacks import make_stack

ADD = re.compile(r'data-row-add="([^"]+)"')


class FormRowsTests(TestCase):
    """Both forms load form-rows.js, and each add button names a template of the page."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.admin = make_user("admin", Role.ADMINISTRATOR)

    def setUp(self) -> None:
        self.client.force_login(self.admin)

    def page(self, url: str) -> str:
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("js/form-rows.js", html)
        for template_id in set(ADD.findall(html)):
            with self.subTest(template=template_id):
                self.assertIn(f'<template id="{template_id}">', html)
        return html

    def test_template_form(self) -> None:
        """Services, ports, variables and volumes: a template each, no Hyperscript."""
        html = self.page(reverse("templates:detail", args=[make_template("Nokia SR Linux").pk]))
        for rows in ("svc", "fwd", "env", "vol"):
            self.assertIn(f'data-row-add="tpl-{rows}" data-row-into="#{rows}-rows"', html)
        self.assertNotIn("on click put", html)
        self.assertNotIn("data-remove-row", html)
        self.assertIn("data-row-remove", html)

    def test_stack_form(self) -> None:
        """Members counted from the rows sent; the lines of a member carry its index; the
        settings count with the formset."""
        stack = make_stack()
        html = self.page(reverse("stacks:detail", args=[stack.pk]))
        count = len(stack.members)
        self.assertIn(
            'data-row-add="member-template" data-row-into="#stack-members"'
            f' data-row-next="{count}"',
            html,
        )
        self.assertIn('data-row-add="pair-template-env" data-row-into="#m0-env"', html)
        self.assertIn('id="m0-env"', html)
        self.assertIn('data-row-into="#m__i__-env" data-row-index="__i__"', html)
        total = "input[name='setting-TOTAL_FORMS']"
        self.assertIn(f'data-row-add="setting-template" data-row-total="{total}"', html)
        self.assertNotIn("data-remove-member", html)
