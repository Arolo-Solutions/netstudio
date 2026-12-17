"""The Terminal buttons and the terminal page."""

from django.urls import reverse

from apps.labs.models import Lab, LabShare
from apps.labs.tests.helpers import make_user
from apps.terminals.services.sessions import open_session
from apps.terminals.tests.helpers import HTMX, TerminalTestCase


class ButtonTests(TerminalTestCase):
    """Where the terminal opens from, for whom."""

    def test_page_and_buttons(self) -> None:
        """The pop-out page; the Terminal button of the Nodes tab and of the map panel."""
        session = open_session(self.lab, self.r1, self.user)
        page = self.client.get(reverse("terminals:page", args=[session.token]))
        self.assertContains(page, "data-terminal")
        self.assertContains(page, "xterm-5.5.0.min.js")
        tab = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=nodes")
        self.assertContains(tab, reverse("terminals:open", args=[self.lab.pk, self.r1.pk]))
        self.assertContains(tab, 'data-action="terminal"', count=2)
        panel = self.client.get(
            reverse("labs:map-panel", args=[self.lab.pk]), {"device": f"node-{self.r1.pk}"}, **HTMX
        )
        self.assertContains(panel, reverse("terminals:open", args=[self.lab.pk, self.r1.pk]))
        reader = make_user("reader")
        LabShare.objects.create(lab=self.lab, user=reader, access=LabShare.Access.READ)
        self.client.force_login(reader)
        tab = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=nodes")
        self.assertNotContains(tab, 'data-action="terminal"')

    def test_button_says_why_it_is_off(self) -> None:
        """A stopped lab: the buttons are disabled with the reason."""
        Lab.objects.filter(pk=self.lab.pk).update(state=Lab.State.STOPPED)
        tab = self.client.get(reverse("labs:detail", args=[self.lab.pk]) + "?tab=nodes")
        self.assertContains(tab, 'data-tip="Terminal: dc is not running: start it first."', count=2)
