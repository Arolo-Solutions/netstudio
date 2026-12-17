"""The edition of this server: what an add-on package changes in NetStudio.

NetStudio alone is the Core edition. An installed package can replace it, without a change to
this code, with one entry point of the group ``netstudio.edition`` that names an ``Edition``::

    [project.entry-points."netstudio.edition"]
    enterprise = "my_package.edition:EDITION"

``config/settings.py`` reads it once, at start, as ``settings.EDITION``: the module that holds the
``Edition`` must not import models. A package that cannot be loaded stops the start, rather than
running as Core without a word.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from importlib import import_module
from importlib.metadata import entry_points

from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import import_string

#: Entry point group an add-on package declares its edition in.
GROUP = "netstudio.edition"


@dataclass(frozen=True)
class TeamTab:
    """A tab an edition adds to the Teams page."""

    key: str
    label: str
    count: int
    template: str
    context: Mapping

    @property
    def count_id(self) -> str:
        """The id of its count, for a swap out of band."""
        return f"{self.key}-count"


@dataclass(frozen=True)
class TeamSource:
    """Where a team takes members from. Those are set there, not in the team dialog."""

    # Names shown: the groups of the directory.
    names: tuple[str, ...]
    # Users of that source: no one else adds them to the team nor takes them out.
    users: frozenset[int]


@dataclass(frozen=True)
class StartLimit:
    """Why an edition refuses the start of a lab, for the start dialog."""

    template: str
    context: Mapping
    # Shown next to Start, disabled.
    refused: str
    # The user may start the lab all the same, with the button "Start anyway".
    anyway: bool = False


@dataclass(frozen=True)
class Edition:
    """What an edition sets. The defaults are the Core edition."""

    name: str = "Core"
    # Django apps of the package, added after those of NetStudio.
    apps: tuple[str, ...] = ()
    # Lab hosts this server may register; None: no limit.
    max_hosts: int | None = 1
    # URL configuration included at the root, pages and REST routes (under api/v1/).
    urls: str = ""
    # Templates added to the More menu of a lab, with the context of that menu.
    lab_menu: tuple[str, ...] = ()
    # Dotted path of a tuple of MCP tools (apps.api.mcp.base.Tool).
    mcp_tools: str = ""
    # Dotted path of a function that returns the OpenAPI paths of the REST routes.
    openapi_paths: str = ""
    # Dotted path of a function that takes the environment and returns Django settings: lists are
    # added to those of Core, dictionaries merged into them, other values set.
    settings: str = ""
    # Dotted path of a function that takes the request and the page to open next, and returns the
    # (label, URL) of each sign-in button added to the sign-in page.
    sign_in_links: str = ""
    # Dotted path of a function that returns what the texts call the other source of accounts of the
    # package ("the company directory"), empty while it is off.
    sign_in_source: str = ""
    # Dotted path of a function that returns how the people of that source get their role, for the
    # Users tab.
    sign_in_role: str = ""
    # Dotted path of a function that takes the request and returns the tabs added to the Teams page
    # (TeamTab).
    team_tabs: str = ""
    # Dotted path of a function that returns, by team id, the source of the members of the teams
    # that are not managed in NetStudio alone (TeamSource).
    team_sources: str = ""
    # Dotted paths of functions that take a user and return the ids of the hosts they cannot put a
    # lab on, and of the templates they cannot add to a lab (apps.core.allowed).
    denied_hosts: str = ""
    denied_templates: str = ""
    # Dotted path of a function that takes templates and returns, by id, the (icon, name) of who can
    # use each one: the Access column of the Templates page. A template left out is for everyone.
    template_access: str = ""
    # Templates added to the side of the settings of a host, and of the page of a template.
    host_panels: tuple[str, ...] = ()
    template_panels: tuple[str, ...] = ()
    # Dotted path of a function that takes a lab, the user and ``anyway`` (the user confirmed), and
    # raises LabActionRefused when the lab cannot start or resume. Called with the lab locked, in
    # the transaction that starts it.
    start_check: str = ""
    # Dotted path of a function that takes a lab and the user and returns the StartLimit of the
    # start dialog, or None.
    start_limit: str = ""
    # Dotted path of a form (data, team) added to the team dialog, with a
    # ``template_name`` and a ``save(team)``.
    team_form: str = ""
    # Dotted path of a function that takes the teams and returns what each uses, by id, and the
    # template that shows it (``usage``): a column of the Teams tab.
    team_usage: str = ""
    team_usage_template: str = ""
    # Templates added to the new lab dialog and to the side of the settings of a lab; dotted path of
    # a function that takes a new lab, its creator and what the dialog posted.
    new_lab_fields: tuple[str, ...] = ()
    lab_panels: tuple[str, ...] = ()
    lab_created: str = ""
    # Dotted path of a function that takes each event (apps.core.events.Event).
    record_event: str = ""
    # Templates added at the top of the Activity page: its tabs.
    activity_tabs: tuple[str, ...] = ()
    # Dotted names of the views of the package that are open without a session: the security tests
    # of Core refuse any other.
    public_views: tuple[str, ...] = ()
    # Those that take a POST from another site, without the CSRF token: each needs its own check.
    cross_site_views: tuple[str, ...] = ()
    # How to keep the labs of a host before deleting it, shown while it still has some.
    keep_labs_hint: str = (
        "Export the ones to keep (the data of their volumes is not exported), delete them, then"
        " delete the host."
    )


def apply_settings(edition: Edition, values: dict, env: Mapping[str, str]) -> None:
    """Add what ``edition`` sets to ``values``, the settings of Core."""
    if not edition.settings:
        return
    module, name = edition.settings.rsplit(".", 1)
    for key, value in getattr(import_module(module), name)(env).items():
        current = values.get(key)
        if isinstance(current, list):
            values[key] = [*current, *value]
        elif isinstance(current, dict):
            values[key] = {**current, **value}
        else:
            values[key] = value


def call(path: str, *args, default=None):
    """Call the function an edition names at ``path``; ``default`` when it names none."""
    if not path:
        return default
    return import_string(path)(*args)


def load_edition() -> Edition:
    """Return the edition of the installed add-on package, else the Core edition."""
    found = list(entry_points(group=GROUP))
    if not found:
        return Edition()
    if len(found) > 1:
        values = ", ".join(sorted(point.value for point in found))
        raise ImproperlyConfigured(f"Several NetStudio editions are installed: {values}.")
    try:
        edition = found[0].load()
    except (ImportError, AttributeError) as error:
        raise ImproperlyConfigured(
            f"The NetStudio edition {found[0].value} cannot be loaded: {error}."
        ) from error
    if not isinstance(edition, Edition):
        raise ImproperlyConfigured(f"{found[0].value} is not a NetStudio Edition.")
    return edition
