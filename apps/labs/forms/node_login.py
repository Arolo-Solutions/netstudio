"""Login form of a node, opened from the Nodes tab in any lab state."""

from django import forms

_INPUT = {"class": "form-control ns-mono", "autocomplete": "off"}


class NodeLoginForm(forms.Form):
    """Username and password of the node; empty: the template login.

    The checks are those of ``node_login.check_login`` (the service adds them to the form).
    """

    username = forms.CharField(required=False, strip=False, widget=forms.TextInput(attrs=_INPUT))
    password = forms.CharField(required=False, strip=False, widget=forms.TextInput(attrs=_INPUT))
