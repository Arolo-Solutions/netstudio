"""Settings of a stack instance (provisioning): the lines of the stack form, ``${setting:..}``."""

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.accounts.roles import Role
from apps.catalog.forms.stack import settings_formset
from apps.catalog.models import Stack
from apps.catalog.services import instance_settings as iset
from apps.catalog.services.provision_steps import StepsContext, validate_steps
from apps.catalog.tests.images.factories import make_user
from apps.catalog.tests.test_stack_steps import CALL
from apps.catalog.tests.test_stacks import form_data, make_stack, settings_post


class CheckSettingTests(SimpleTestCase):
    """One declared setting: name, default, label (the rows of the stack form)."""

    def test_good(self) -> None:
        """A good setting has no problem; it is stored with its label, or its name as label."""
        self.assertEqual(iset.check_setting("bgp_as", "65000", "AS number"), {})
        self.assertEqual(
            iset.declared("region", "eu-west", ""),
            {"name": "region", "label": "region", "default": "eu-west"},
        )
        self.assertEqual(iset.names([iset.declared("a", "1", "")]), {"a"})

    def test_problems_by_field(self) -> None:
        """Bad names, a missing default, an unsafe default, a long label."""
        for args, field, part in [
            (("Bgp", "1", ""), "name", "Lower case"),
            (("1x", "1", ""), "name", "Lower case"),
            (("", "1", ""), "name", "Lower case"),
            (("bgp_as", "", ""), "default", "Give a default"),
            (("bgp_as", '6"5', ""), "default", "letters, digits"),
            (("bgp_as", "65 000", ""), "default", "letters, digits"),
            (("a", "1", "x" * 101), "label", "At most 100"),
        ]:
            with self.subTest(args=args):
                problems = iset.check_setting(*args)
                self.assertIn(part, problems[field])

    def test_values(self) -> None:
        """The safe alphabet only: a value ends up inside the text of a step."""
        for good in ["65000", "1.5", "eu-west_1", "a:b/c@d", ""]:
            self.assertEqual(iset.check_value(good), "", good)
        for bad in ['a"b', "a b", "a\nb", "a'b", "a\\b", "${x}", "x" * 101]:
            self.assertNotEqual(iset.check_value(bad), "", bad)


class SettingsFormSetTests(TestCase):
    """The rows of the settings table (StackForm.settings)."""

    def test_rows_of_a_stored_stack(self) -> None:
        """A stored stack shows a row per setting; a label equal to the name shows empty."""
        stack = Stack(
            instance_settings=[
                {"name": "bgp_as", "label": "AS number", "default": "65000"},
                {"name": "region", "label": "region", "default": "eu"},
            ]
        )
        rows = [form.initial for form in settings_formset(stack)]
        self.assertEqual(
            rows,
            [
                {"name": "bgp_as", "default": "65000", "label": "AS number"},
                {"name": "region", "default": "eu", "label": ""},
            ],
        )

    def test_posted_rows(self) -> None:
        """Empty or removed rows declare nothing; a name twice is refused on its second row."""
        data = settings_post(("bgp_as", "65000", "AS"), ("", "", ""), ("region", "eu", ""))
        data["setting-TOTAL_FORMS"] = "5"  # rows 3 and 4 were removed in the page
        formset = settings_formset(Stack(), data)
        self.assertTrue(formset.is_valid())
        self.assertEqual(
            formset.declared(),
            [
                {"name": "bgp_as", "label": "AS", "default": "65000"},
                {"name": "region", "label": "region", "default": "eu"},
            ],
        )
        twice = settings_formset(Stack(), settings_post(("a", "1", ""), ("a", "2", "")))
        self.assertFalse(twice.is_valid())
        self.assertEqual(twice.forms[1].errors["name"], ["a is declared twice."])
        self.assertEqual(twice.declared(), [{"name": "a", "label": "a", "default": "1"}])

    def test_post_without_rows(self) -> None:
        """A post without the rows (no management form) declares no setting."""
        formset = settings_formset(Stack(), {"name": "x"})
        self.assertTrue(formset.is_valid())
        self.assertEqual(formset.declared(), [])


class ValidateStepsSettingTests(SimpleTestCase):
    """``${setting:..}`` is checked against the settings the stack declares."""

    def test_declared_and_unknown(self) -> None:
        """A declared setting passes, an undeclared one is refused naming it."""
        step = {**CALL, "body": '{"as": "${setting:bgp_as}"}'}
        context = StepsContext(settings={"bgp_as"})
        self.assertEqual(validate_steps([step], context), [])
        errors = validate_steps([{**CALL, "body": "${setting:nope}"}], context)
        self.assertIn("declares no setting 'nope'", errors[0])

    def test_not_checked_without_a_context(self) -> None:
        """A pack alone cannot know the settings of the stacks that apply it."""
        self.assertEqual(validate_steps([{**CALL, "body": "${setting:x}"}]), [])

    def test_an_empty_name_is_unknown(self) -> None:
        """``${setting:}`` is not a variable."""
        self.assertIn("unknown variable", validate_steps([{**CALL, "body": "${setting:}"}])[0])


class StackFormSettingsTests(TestCase):
    """The stack form declares the settings and checks the steps against them."""

    @classmethod
    def setUpTestData(cls) -> None:
        """An administrator and a stack."""
        cls.admin = make_user("admin", Role.ADMINISTRATOR)
        cls.stack = make_stack()
        cls.url = reverse("stacks:detail", args=[cls.stack.pk])

    def setUp(self) -> None:
        """Signed in as the administrator."""
        self.client.force_login(self.admin)

    def post(self, **extra):
        """Post the stack form with ``extra`` on top."""
        data = form_data(name=self.stack.name, instance_name="demo", **extra)
        return self.client.post(self.url, data)

    def test_declared_and_used(self) -> None:
        """A step that reads a declared setting is accepted; both are stored."""
        import json

        step = {**CALL, "body": '{"as": "${setting:bgp_as}"}'}
        response = self.post(
            **settings_post(("bgp_as", "65000", "AS number")),
            steps=json.dumps([step]),
            api_url="http://x",
        )
        self.assertEqual(response.status_code, 302)
        stack = Stack.objects.get(pk=self.stack.pk)
        self.assertEqual(
            stack.instance_settings,
            [{"name": "bgp_as", "label": "AS number", "default": "65000"}],
        )
        self.assertEqual(stack.steps, [step])
        page = self.client.get(self.url)
        self.assertContains(page, 'name="setting-0-name" value="bgp_as"')
        self.assertContains(page, 'name="setting-0-label" value="AS number"')
        self.assertContains(page, 'name="setting-TOTAL_FORMS" value="1"')
        self.assertContains(page, 'name="setting-__prefix__-name"')

    def test_emptied_row(self) -> None:
        """A stored setting whose row is emptied is no longer declared."""
        Stack.objects.filter(pk=self.stack.pk).update(
            instance_settings=[{"name": "a", "label": "a", "default": "1"}]
        )
        self.assertEqual(self.post(**settings_post(("", "", ""))).status_code, 302)
        self.assertEqual(Stack.objects.get(pk=self.stack.pk).instance_settings, [])

    def test_unknown_setting_in_a_step_is_refused(self) -> None:
        """A step that reads an undeclared setting: 422, naming it; nothing stored."""
        import json

        step = {**CALL, "body": "${setting:ghost}"}
        response = self.post(steps=json.dumps([step]), api_url="http://x")
        self.assertContains(response, "declares no setting", status_code=422)
        self.assertEqual(Stack.objects.get(pk=self.stack.pk).steps, [])

    def test_bad_rows_are_refused(self) -> None:
        """A bad row: 422, the problem on its field, the Provisioning tab marked."""
        response = self.post(**settings_post(("ok", "1", ""), ("Bad Name", "2", "")))
        self.assertContains(response, "a setting of an instance is wrong", status_code=422)
        self.assertContains(response, "Name: Lower case letters", status_code=422)
        self.assertContains(response, 'value="Bad Name"', status_code=422)
        self.assertIn("provisioning", response.context["form"].error_tabs)
        self.assertEqual(Stack.objects.get(pk=self.stack.pk).instance_settings, [])

    def test_the_stack_form_applies_no_pack(self) -> None:
        """A posted pack position is ignored: the stack keeps no default pack, so the steps of a
        pack are checked when an instance adds it, not by the stack form."""
        from apps.catalog.services import packs
        from apps.catalog.tests.test_packs import make_pack

        pack = make_pack("Kit", steps=[{**CALL, "body": "${setting:bgp_as}"}])
        self.assertEqual(self.post(**{f"pack_{pack.pk}": "1"}).status_code, 302)
        self.assertEqual(packs.stack_packs(self.stack), [])
