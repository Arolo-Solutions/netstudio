"""Stack form: the "New stack" and stack pages.

The page is a form, not a text: identity, tool (web member, login, secrets) and one card per
member. ``rows`` is the form side of the members: ``rows_from_stack`` for a stored stack,
``rows_from_post`` for a POST, ``members_data`` turns rows into the YAML shape that
``parse_data`` checks. The checks stay in one place (``Stack.clean``, ``check_definition``): the
form writes the generated text in ``instance.definition`` and the errors come back as lines of
the page callout, one per problem, naming the member and the setting. Warnings (an image not in
the library yet) are kept in ``warnings`` for the page.
"""

import json
import re
from collections.abc import Mapping
from typing import Any

import yaml
from django import forms
from django.core.exceptions import NON_FIELD_ERRORS
from django.http import QueryDict
from django.urls import reverse_lazy
from django.utils.text import format_lazy, slugify

from apps.catalog.models import Stack
from apps.catalog.services import instance_settings, steps_check, steps_values
from apps.catalog.services.provision_steps import StepsContext, has_http
from apps.catalog.services.stack_definition import (
    MEMBER_ICONS,
    definition_data,
    dump_definition,
    parse_definition,
)
from apps.catalog.services.step_text import for_editor

_INPUT = {"class": "form-control", "autocomplete": "off"}
#: Member fields posted as ``m<index>_<field>``.
_MEMBER_INDEX = re.compile(r"^m(\d+)_key$")
#: Separators of the secret names and of ``wait_for``.
_LIST_SPLIT = re.compile(r"[,\s]+")


def _row(**extra) -> dict[str, Any]:
    """Return an empty member row, with ``extra`` set."""
    row: dict[str, Any] = {
        "key": "",
        "template": "linux",
        "icon": "",
        "image": "",
        "cpu": "",
        "memory_mb": "",
        "wait_for": "",
        "entrypoint": "",
        "cmd": "",
        "exec": "",
        "mgmt": True,
        "advanced": "",
        "env": [],
        "volumes": [],
        "forwards": [],
        "files": [],
        "web": False,
        "has_error": False,
    }
    row.update(extra)
    return row


def rows_from_stack(stack: Stack) -> list[dict[str, Any]]:
    """Return the form rows of a stored stack (a new stack starts with one empty row)."""
    if not stack.pk or not stack.members:
        return [_row(web=True)]
    return rows_from_members(stack.members, stack.web)


def rows_from_members(members: list[dict], web: str) -> list[dict[str, Any]]:
    """Return the form rows of parsed members (``parse_definition``), ``web`` the web key."""
    rows = []
    for member in members:
        advanced = member.get("advanced") or {}
        rows.append(
            _row(
                key=member["key"],
                template=member["template"],
                icon=member.get("icon", ""),
                image=member.get("image") or "",
                cpu=member.get("cpu") or "",
                memory_mb=member.get("memory_mb") or "",
                wait_for=", ".join(member.get("wait_for") or []),
                entrypoint=member.get("entrypoint") or "",
                cmd=member.get("cmd") or "",
                exec="\n".join(member.get("exec") or []),
                mgmt=member.get("mgmt", True),
                advanced=yaml.safe_dump(advanced, sort_keys=False) if advanced else "",
                env=list(member.get("env", {}).items()),
                volumes=[(v["name"], v["path"]) for v in member.get("volumes", [])],
                forwards=[
                    {
                        "port": str(f["port"]),
                        "protocol": f["protocol"],
                        "description": f["description"],
                    }
                    for f in member.get("forwards", [])
                ],
                files=[(f["path"], f["content"]) for f in member.get("files", [])],
                web=member["key"] == web,
            )
        )
    return rows


def _pairs(post, first: str, second: str) -> list[tuple[str, str]]:
    """Return the non-empty rows of two parallel lists of fields."""
    keys, values = post.getlist(first), post.getlist(second)
    pairs = []
    for index, key in enumerate(keys):
        value = values[index] if index < len(values) else ""
        if key.strip() or value.strip():
            pairs.append((key.strip(), value))
    return pairs


def split_forward(text: str) -> dict[str, str]:
    """Turn ``4030/tcp HTTPS`` into ``{port, protocol, description}`` (the old one-field form)."""
    head, _, description = text.strip().partition(" ")
    port, _, protocol = head.partition("/")
    return {
        "port": port.strip(),
        "protocol": protocol.strip() or "tcp",
        "description": description.strip(),
    }


def forwards_from_post(post, field: str) -> list[dict[str, str]]:
    """Return the port forwards of a member of a POST: one row per ``<field>fwd_port`` (port,
    protocol list, description), and the lines of the old ``<field>fwd`` field still read."""
    ports = post.getlist(field + "fwd_port")
    protocols = post.getlist(field + "fwd_proto")
    descriptions = post.getlist(field + "fwd_desc")
    rows = []
    for index, port in enumerate(ports):
        port = port.strip()
        description = descriptions[index].strip() if index < len(descriptions) else ""
        if port or description:
            protocol = protocols[index].strip() if index < len(protocols) else "tcp"
            rows.append({"port": port, "protocol": protocol or "tcp", "description": description})
    rows += [split_forward(line) for line in post.getlist(field + "fwd") if line.strip()]
    return rows


def forward_text(forward: dict[str, str]) -> str:
    """Return a forward as ``4030/tcp HTTPS`` for the definition."""
    return f"{forward['port']}/{forward['protocol']} {forward['description']}".strip()


def rows_from_post(post) -> list[dict[str, Any]]:
    """Return the form rows of a POST, in the order of their indexes."""
    indexes = sorted(int(m[1]) for name in post if (m := _MEMBER_INDEX.match(name)))
    web = post.get("web", "")
    rows = []
    for index in indexes:
        field = f"m{index}_"
        rows.append(
            _row(
                key=post.get(field + "key", "").strip(),
                template=post.get(field + "template", "").strip(),
                icon=post.get(field + "icon", "").strip(),
                image=post.get(field + "image", "").strip(),
                cpu=post.get(field + "cpu", "").strip(),
                memory_mb=post.get(field + "memory_mb", "").strip(),
                wait_for=post.get(field + "wait_for", "").strip(),
                entrypoint=post.get(field + "entrypoint", "").strip(),
                cmd=post.get(field + "cmd", "").strip(),
                exec=post.get(field + "exec", ""),
                mgmt=field + "mgmt" in post,
                advanced=post.get(field + "advanced", ""),
                env=_pairs(post, field + "env_k", field + "env_v"),
                volumes=_pairs(post, field + "vol_n", field + "vol_p"),
                forwards=forwards_from_post(post, field),
                files=[
                    (path, content)
                    for path, content in zip(
                        post.getlist(field + "file_p"),
                        post.getlist(field + "file_c"),
                        strict=False,
                    )
                    if path.strip()
                ],
                web=web == str(index),
            )
        )
    return rows


def steps_context(members: list[str], secrets: list[str], declared: list[dict]) -> StepsContext:
    """What the steps of a stack may name: its ``members`` and ``secrets`` and the ``declared``
    settings. A stack sends no pack file (it applies no pack by default)."""
    return StepsContext(
        members=set(members),
        secrets=set(secrets),
        files=set(),
        settings=instance_settings.names(declared),
    )


def _number(text: str) -> Any:
    """Return ``text`` as an int or a float when it is one, else as it is (the checks refuse it)."""
    if re.fullmatch(r"\d+", text):
        return int(text)
    if re.fullmatch(r"\d*\.\d+", text):
        return float(text)
    return text


def members_data(rows: list[dict[str, Any]]) -> tuple[dict[str, dict], list[str]]:
    """Return the members in the YAML shape (``parse_data``) and the problems of the rows."""
    members: dict[str, dict] = {}
    problems: list[str] = []
    for number, row in enumerate(rows, start=1):
        key = row["key"]
        if not key:
            problems.append(f"Member {number}: enter a name.")
            continue
        where = f"members.{key}"
        if key in members:
            problems.append(f"{where}: two members are named {key}.")
            continue
        spec: dict[str, Any] = {"template": row["template"]}
        for name in ("icon", "image", "entrypoint", "cmd"):
            if row[name]:
                spec[name] = row[name]
        if row["cpu"]:
            spec["cpu"] = _number(row["cpu"])
        if row["memory_mb"]:
            spec["memory_mb"] = _number(row["memory_mb"])
        for name, pairs in (("env", row["env"]), ("volumes", row["volumes"])):
            if not pairs:
                continue
            names = [k for k, _ in pairs]
            if len(set(names)) != len(names):
                problems.append(f"{where}.{name}: a name is listed twice.")
            spec[name] = dict(pairs)
        if row["forwards"]:
            spec["forwards"] = [forward_text(f) for f in row["forwards"]]
        if row["files"]:
            paths = [p.strip() for p, _ in row["files"]]
            if len(set(paths)) != len(paths):
                problems.append(f"{where}.files: a path is listed twice.")
            spec["files"] = {p.strip(): c for p, c in row["files"]}
        if row["wait_for"]:
            spec["wait_for"] = [w for w in _LIST_SPLIT.split(row["wait_for"]) if w]
        if row["exec"].strip():
            spec["exec"] = [line for line in row["exec"].splitlines() if line.strip()]
        if not row["mgmt"]:
            spec["mgmt"] = False
        if row["advanced"].strip():
            try:
                advanced = yaml.safe_load(row["advanced"])
            except yaml.YAMLError as exc:
                problems.append(
                    f"{where}.advanced: not valid YAML ({getattr(exc, 'problem', None) or exc})."
                )
            else:
                spec["advanced"] = advanced
        members[key] = spec
    return members, problems


#: The tabs of the stack page (``stack/form.html``, in order) and the fields each one holds.
#: Members has no field: its rows say when they are wrong (``has_error``).
TAB_FIELDS = {
    "identity": ("name", "vendor", "logo", "instance_name", "description"),
    "tool": ("login_username", "login_password", "secrets"),
    "members": (),
    "provisioning": ("api_url", "api_auth", "api_insecure", "steps"),
}
#: Starts of the callout lines that belong to the Provisioning tab (steps, packs, settings).
_PROVISIONING_LINES = ("Provisioning", "Pack ")
#: Starts of the callout lines about the connection to the tool (address, settings).
_CONNECTION_LINES = ("Provisioning: give the API address", "Provisioning: a setting")
#: Prefix of the fields of the settings rows (``setting-0-name``).
SETTINGS_PREFIX = "setting"


class SettingForm(forms.Form):
    """One setting a stack declares: a row of the "Settings of an instance" table."""

    name = forms.CharField(required=False, strip=True)
    default = forms.CharField(required=False, strip=True)
    label = forms.CharField(required=False, strip=True)

    def clean(self) -> dict:
        """The checks of ``instance_settings``, on the field they are about."""
        data = super().clean()
        problems = instance_settings.check_setting(
            data.get("name", ""), data.get("default", ""), data.get("label", "")
        )
        for name, problem in problems.items():
            self.add_error(name, problem)
        return data


class BaseSettingFormSet(forms.BaseFormSet):
    """The rows of the settings table. A row left empty, or removed in the page, declares
    nothing; a name may be declared once."""

    def _construct_form(self, i: int, **kwargs) -> forms.Form:
        """Every row may be empty (a stored row emptied is a removed setting)."""
        kwargs["empty_permitted"] = True
        return super()._construct_form(i, **kwargs)

    def clean(self) -> None:
        """Refuse a name declared twice, on the second row."""
        seen: set[str] = set()
        for form in self.forms:
            name = (getattr(form, "cleaned_data", None) or {}).get("name")
            if not name:
                continue
            if name in seen:
                form.add_error("name", f"{name} is declared twice.")
            seen.add(name)

    def declared(self) -> list[dict]:
        """The settings of the valid rows, in order, as the stack stores them."""
        self.is_valid()
        return [
            instance_settings.declared(
                form.cleaned_data["name"], form.cleaned_data["default"], form.cleaned_data["label"]
            )
            for form in self.forms
            if not form.errors and (getattr(form, "cleaned_data", None) or {}).get("name")
        ]


SettingFormSet = forms.formset_factory(SettingForm, formset=BaseSettingFormSet, extra=0)


def settings_formset(stack: Stack, data=None) -> BaseSettingFormSet:
    """The settings rows of ``stack``, or of a post (a post without them declares none)."""
    if data is None:
        rows = [
            {"name": s["name"], "default": s["default"], "label": s.get("label", "")}
            for s in stack.instance_settings or []
        ]
        # A label equal to the name is the stored form of "no label": shown empty.
        for row in rows:
            if row["label"] == row["name"]:
                row["label"] = ""
        return SettingFormSet(initial=rows, prefix=SETTINGS_PREFIX)
    if f"{SETTINGS_PREFIX}-TOTAL_FORMS" not in data:
        data = data.copy()
        data[f"{SETTINGS_PREFIX}-TOTAL_FORMS"] = "0"
        data[f"{SETTINGS_PREFIX}-INITIAL_FORMS"] = "0"
    return SettingFormSet(data, prefix=SETTINGS_PREFIX)


class StackForm(forms.ModelForm):
    """Name, description, logo, instance name, tool settings and members of a stack."""

    login_username = forms.CharField(
        required=False, label="Default login", widget=forms.TextInput(attrs=_INPUT)
    )
    login_password = forms.CharField(
        required=False, label="Default password", widget=forms.TextInput(attrs=_INPUT)
    )
    secrets = forms.CharField(
        required=False,
        label="Secrets",
        widget=forms.TextInput(attrs={**_INPUT, "class": "form-control ns-mono"}),
    )

    steps = forms.CharField(
        required=False,
        widget=forms.HiddenInput(
            attrs={
                "id": "id_steps",
                "data-steps-input": "",
                "data-steps-packs": "steps-packs",
                "data-steps-file-url": reverse_lazy("packs:step-file"),
                "data-steps-args-url": reverse_lazy("packs:step-args"),
                "data-steps-keep-url": reverse_lazy("packs:step-keep"),
                "data-steps-check-url": format_lazy(
                    "{}?for=stack", reverse_lazy("packs:steps-check")
                ),
                "data-steps-catalog": "steps-catalog",
            }
        ),
    )
    api_url = forms.CharField(
        required=False,
        label="API address",
        widget=forms.TextInput(
            attrs={
                **_INPUT,
                "class": "form-control ns-mono",
                "placeholder": "e.g. https://${ip:app}:4030",
            }
        ),
    )
    api_auth = forms.CharField(
        required=False,
        label="Authorization header",
        widget=forms.TextInput(
            attrs={
                **_INPUT,
                "class": "form-control ns-mono",
                "placeholder": "e.g. Bearer ${capture:token}",
            }
        ),
    )
    api_insecure = forms.BooleanField(
        required=False,
        label="Accept a self-signed certificate",
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )

    class Meta:
        model = Stack
        fields = ["name", "vendor", "description", "logo", "instance_name"]
        widgets = {
            "name": forms.TextInput(attrs={**_INPUT, "placeholder": "e.g. Prelude Collector"}),
            "vendor": forms.TextInput(attrs={**_INPUT, "placeholder": "e.g. Arolo"}),
            "description": forms.TextInput(attrs={**_INPUT, "placeholder": "What the tool does"}),
            "logo": forms.Select(attrs={"class": "form-select"}),
            "instance_name": forms.TextInput(
                attrs={**_INPUT, "class": "form-control ns-mono", "placeholder": "e.g. collector"}
            ),
        }
        labels = {"instance_name": "Instance name"}

    def __init__(self, *args, **kwargs) -> None:
        """Fill the tool fields, the member rows and the settings rows from the stack, or from
        the POST."""
        super().__init__(*args, **kwargs)
        self.warnings: list[str] = []
        stack = self.instance
        self.settings = settings_formset(stack, self.data if self.is_bound else None)
        if not self.is_bound:
            login = stack.login or {}
            self.initial.setdefault("login_username", login.get("username", ""))
            self.initial.setdefault("login_password", login.get("password", ""))
            self.initial.setdefault("secrets", ", ".join(stack.secrets or []))
            api = stack.api or {}
            self.initial.setdefault("api_url", api.get("url", ""))
            self.initial.setdefault("api_auth", api.get("auth", ""))
            self.initial.setdefault("api_insecure", api.get("insecure_tls", False))
            self.initial.setdefault("steps", json.dumps(for_editor(stack.steps or [])))
            self.rows = rows_from_stack(stack)
        else:
            self.rows = rows_from_post(self.data)
            if not self.rows:
                self.rows = [_row(web=True)]

    @property
    def library(self) -> list[str]:
        """The references of the ready images of the library: the only ones a member can use
        (a member picks from this list, no free text)."""
        if not hasattr(self, "_library"):
            from apps.catalog.models import Image

            self._library = list(
                Image.objects.live()
                .filter(status=Image.Status.READY)
                .order_by("reference")
                .values_list("reference", flat=True)
                .distinct()
            )
        return self._library

    def _check_images(self) -> None:
        """Refuse an image that is not in the library, unless the stack already had it for that
        member (an image the library lost keeps the stack editable)."""
        stored = {m["key"]: m.get("image") or "" for m in (self.instance.members or [])}
        for number, row in enumerate(self.rows, start=1):
            image = row["image"]
            if image and image not in self.library and image != stored.get(row["key"]):
                self.add_error(
                    None,
                    f"Member {number}: the image {image} is not in the library. Add it on the"
                    " Images page, then pick it.",
                )

    @property
    def blank_row(self) -> dict[str, Any]:
        """An empty member row: the model of the "Add a member" button."""
        return _row()

    def clean(self) -> dict:
        """Give a new stack its slug and write the definition the rows describe."""
        data = super().clean()
        name = data.get("name") or ""
        if not self.instance.pk and name:
            slug = slugify(name)[:100]
            if slug and Stack.objects.filter(slug=slug).exists():
                self.add_error("name", f"Another stack has the same short name ({slug}).")
            else:
                self.instance.slug = slug
        self.instance.definition = dump_definition(self._definition_data(data))
        self._check_images()
        self._provisioning(data)
        return data

    def _provisioning(self, data: dict) -> None:
        """Parse the steps and the API settings, check the sequence of the stack."""
        steps, error = steps_check.parse(data.get("steps"))
        if error:
            self.add_error(None, f"Provisioning steps: not valid JSON ({error}).")
            return
        declared = self.settings.declared()
        if self.settings.is_valid():
            self.instance.instance_settings = declared
        else:
            self.add_error(None, "Provisioning: a setting of an instance is wrong (marked).")
        # A stack applies no pack by default (owner, 2026-11-04): an instance chooses its packs,
        # and their steps are checked when they are added to it.
        members, secrets, _ = self.provisioning_names()
        context = steps_context(members, secrets, declared)
        steps, lines = steps_check.problems(steps, context)
        problems = [f"Provisioning {line}" for line in lines]
        for problem in problems:
            self.add_error(None, problem)
        if not problems:
            self.instance.steps = steps
        api = {
            "url": (data.get("api_url") or "").strip(),
            "auth": (data.get("api_auth") or "").strip(),
            "insecure_tls": bool(data.get("api_insecure")),
        }
        if not api["url"] and has_http(steps):
            self.add_error(
                None,
                "Provisioning: give the API address of the tool (its API request steps call it).",
            )
        self.instance.api = api if any(api.values()) else {}

    def provisioning_names(self) -> tuple[list[str], list[str], list[dict]]:
        """The member keys, the secret names and the settings (``{name, label, default}``) the
        page holds: posted (the live check, a refused save) or stored."""
        if self.is_bound:
            secrets = self.data.get("secrets", "")
            declared = self.settings.declared()
        else:
            secrets = self.initial.get("secrets", "")
            declared = self.instance.instance_settings or []
        members = list(dict.fromkeys(row["key"] for row in self.rows if row["key"]))
        return members, [n for n in _LIST_SPLIT.split(secrets) if n], declared

    def steps_catalog(self) -> dict:
        """The data of the steps editor (``steps_values.catalog``) for what the page holds, and
        what it draws of the steps it opens with (``steps_values.editor_state``)."""
        members, secrets, declared = self.provisioning_names()
        catalog = steps_values.catalog(members, secrets, [s["name"] for s in declared])
        return catalog | steps_values.editor_state_of_text(self["steps"].value())

    def steps_count(self) -> int:
        """The steps of the stack the page holds, those of its loops not counted: the count of
        the Provisioning tab."""
        return steps_check.top_count(self["steps"].value())

    def _definition_data(self, data: dict) -> dict:
        """Return the YAML shape of the posted stack; the rows' own problems become errors."""
        members, problems = members_data(self.rows)
        for problem in problems:
            self.add_error(None, problem)
        web = next((row["key"] for row in self.rows if row["web"] and row["key"]), "")
        username = (data.get("login_username") or "").strip()
        login = {"username": username, "password": data.get("login_password") or ""}
        names = [n for n in _LIST_SPLIT.split(data.get("secrets") or "") if n]
        result = definition_data(web, login if username else None, names, [])
        result["members"] = members
        return result

    @property
    def error_tabs(self) -> list[str]:
        """The tabs of the page that hold an error, in the order of the page: the page marks
        them and opens the first one.

        A tab is wrong when one of its fields is, Members when one of its rows is, Provisioning
        also when a line of the callout is about the steps, a pack or the settings.
        """
        if not self.is_bound or not self.errors:
            return []
        lines = [str(error) for error in self.non_field_errors()]
        tabs = []
        for tab, names in TAB_FIELDS.items():
            wrong = any(name in self.errors for name in names)
            if tab == "members":
                wrong = any(row["has_error"] for row in self.rows)
            elif tab == "provisioning":
                wrong = wrong or any(line.startswith(_PROVISIONING_LINES) for line in lines)
            if wrong:
                tabs.append(tab)
        return tabs

    @property
    def connection_has_error(self) -> bool:
        """Whether a field of the connection to the tool is wrong: the address, the header, the
        certificate box, a settings row, or a line of the callout about them. The page then
        shows those fields unfolded."""
        if not self.is_bound or not self.errors:
            return False
        if any(name in self.errors for name in ("api_url", "api_auth", "api_insecure")):
            return True
        if any(self.settings.errors) or self.settings.non_form_errors():
            return True
        lines = [str(error) for error in self.non_field_errors()]
        return any(line.startswith(_CONNECTION_LINES) for line in lines)

    def _update_errors(self, errors) -> None:
        """Show the errors of the definition as lines of the callout: it is not a field here."""
        error_dict = getattr(errors, "error_dict", None)
        if error_dict and "definition" in error_dict:
            error_dict.setdefault(NON_FIELD_ERRORS, []).extend(error_dict.pop("definition"))
        super()._update_errors(errors)

    def _post_clean(self) -> None:
        """Run the model checks, then keep the warnings and mark the invalid fields."""
        super()._post_clean()
        self.warnings = getattr(self.instance, "warnings", [])
        lines = [str(error) for error in self.non_field_errors()]
        for number, row in enumerate(self.rows, start=1):
            key = row["key"]
            marks = (f"members.{key}", f"members: {key!r}", f"web: {key} ") if key else ()
            marks = (*marks, f"Member {number}:")
            row["has_error"] = any(line.startswith(marks) for line in lines)
        for name in self.errors:
            if name in self.fields:
                widget = self.fields[name].widget
                widget.attrs["class"] = f"{widget.attrs.get('class', '')} is-invalid".strip()


#: The icons a member offers, for the form: ``(value, label)``, none first.
MEMBER_ICON_CHOICES = [("", "Template default"), *[(name, name) for name in MEMBER_ICONS]]


def post_from_rows(rows: list[dict[str, Any]]) -> QueryDict:
    """Return the POST of the member rows, as the page sends them (``rows_from_post`` reads it
    back): the agent's definition goes through the same form as the page."""
    post = QueryDict(mutable=True)
    for index, row in enumerate(rows):
        field = f"m{index}_"
        for name in ("key", "template", "icon", "image", "cpu", "memory_mb", "wait_for"):
            post[field + name] = str(row[name])
        for name in ("entrypoint", "cmd", "exec", "advanced"):
            post[field + name] = row[name]
        if row["mgmt"]:
            post[field + "mgmt"] = "on"
        for first, second, pairs in (
            ("env_k", "env_v", row["env"]),
            ("vol_n", "vol_p", row["volumes"]),
            ("file_p", "file_c", row["files"]),
        ):
            for key, value in pairs:
                post.appendlist(field + first, str(key))
                post.appendlist(field + second, str(value))
        for forward in row["forwards"]:
            post.appendlist(field + "fwd_port", forward["port"])
            post.appendlist(field + "fwd_proto", forward["protocol"])
            post.appendlist(field + "fwd_desc", forward["description"])
        if row["web"]:
            post["web"] = str(index)
    return post


def post_from_definition(data: Mapping) -> tuple[QueryDict | None, list[str]]:
    """Turn the body of ``save_stack`` into the POST of the stack
    page: ``definition`` (the YAML text: web, login, secrets, members), ``steps`` (a list),
    ``instance_settings`` (``[{name, default, label}]``), ``api`` (``{url, auth, insecure_tls}``)
    and the identity fields. Returns ``(post, [])``, or ``(None, errors)`` when the definition
    does not parse."""
    checked = parse_definition(str(data.get("definition") or ""))
    if checked.errors or checked.definition is None:
        return None, list(checked.errors)
    definition = checked.definition
    post = post_from_rows(rows_from_members(definition["members"], definition["web"]))
    for name in ("name", "vendor", "description", "logo", "instance_name"):
        if data.get(name) is not None:
            post[name] = str(data[name])
    login = definition["login"] or {}
    post["login_username"] = login.get("username", "")
    post["login_password"] = login.get("password", "")
    post["secrets"] = ", ".join(definition["secrets"])
    post["steps"] = json.dumps(data.get("steps") or [])
    api = data.get("api") or {}
    post["api_url"] = str(api.get("url") or "")
    post["api_auth"] = str(api.get("auth") or "")
    if api.get("insecure_tls"):
        post["api_insecure"] = "on"
    declared = data.get("instance_settings") or []
    post[f"{SETTINGS_PREFIX}-TOTAL_FORMS"] = str(len(declared))
    post[f"{SETTINGS_PREFIX}-INITIAL_FORMS"] = "0"
    for index, setting in enumerate(declared):
        for name in ("name", "default", "label"):
            post[f"{SETTINGS_PREFIX}-{index}-{name}"] = str(setting.get(name) or "")
    return post, []
