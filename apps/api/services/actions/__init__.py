"""Actions of the public API and the MCP tools.

Each action takes the ``Caller`` and plain values (from a JSON body, a query string or MCP
tool arguments) and returns JSON-ready data. It checks the access with
``apps.api.services.access``, the token scope with ``Caller.require_write`` on every change,
then calls the same services (and validates with the same forms) as the UI views. No
business rule is written here: only the translation between JSON and those services.
"""
