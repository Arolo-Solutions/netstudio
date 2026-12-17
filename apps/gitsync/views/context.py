"""Context of the Git panels of the lab page, used by the labs views and the gitsync views.

- Settings tab: the "Git repository" panel (link form, public key, server key, test).
- Configurations tab: the Git bar (repository, last pull and push, counts) and the node badges.
"""

from apps.gitsync.forms import GitRemoteForm
from apps.gitsync.models import GitRemote
from apps.gitsync.services.errors import READ_ONLY_PUSH
from apps.gitsync.services.keys import host_fingerprint
from apps.gitsync.services.link import lab_remote
from apps.gitsync.services.operations import active_git_operation, failed_git_operation
from apps.gitsync.services.push import unpushed_shas
from apps.gitsync.services.status import attach_statuses
from apps.labs.models import Lab, Node


def connection_badge(remote: GitRemote | None) -> tuple[str, str] | None:
    """Return the class and text of the connection badge of the Settings panel, or None."""
    if remote is None:
        return None
    if remote.host_key_pending:
        return "badge--rose", "Server key changed"
    if remote.last_test_at is None:
        return "badge--gray", "Not tested"
    if remote.can_push is None:
        return "badge--rose", "Connection failed"
    if remote.can_push:
        return "badge--green", "Connection OK · write access"
    return "badge--amber", "Connection OK · read only"


def settings_panel_context(
    lab: Lab, can_write: bool, form: GitRemoteForm | None = None, remote: GitRemote | None = None
) -> dict:
    """Return the context of ``git_remote/partials/settings_panel.html``."""
    if remote is None and form is None:
        remote = lab_remote(lab)
    if form is None:
        instance = remote or GitRemote(lab=lab, folder=lab.name)
        form = GitRemoteForm(instance=instance)
    fingerprint, key_type = host_fingerprint(remote.host_key) if remote else ("", "")
    pending = ("", "")
    if remote and remote.host_key_pending and remote.host_key_pending != "unknown":
        pending = host_fingerprint(remote.host_key_pending)
    return {
        "lab": lab,
        "can_write": can_write,
        "git_form": form,
        "git_remote": remote,
        "git_badge": connection_badge(remote),
        "git_fingerprint": fingerprint,
        "git_key_type": key_type,
        "git_pending_fingerprint": pending[0],
        "git_pending_type": pending[1],
    }


def bar_context(lab: Lab, remote: GitRemote, can_write: bool, nodes: list[Node]) -> dict:
    """Return the context of ``git_remote/partials/status_bar.html``; badges set on ``nodes``.

    ``git_op`` is the Git operation of the lab not over yet (the bar follows it);
    ``git_failed`` the last Git operation when it failed (the bar says why until the next one);
    ``unpushed_shas`` the commits not pushed (``not pushed`` badge of the versions table).
    """
    attach_statuses(remote, nodes)
    git_op = active_git_operation(lab)
    return {
        "lab": lab,
        "git_remote": remote,
        "can_write": can_write,
        "cfg_nodes": nodes,
        "git_op": git_op,
        "git_failed": None if git_op else failed_git_operation(lab),
        "unpushed_shas": unpushed_shas(remote) if remote.ahead else set(),
        "read_only_push": READ_ONLY_PUSH,
    }


def packs_tab_context(lab: Lab, can_write: bool, is_admin: bool) -> dict:
    """Return the context of the Packs tab: the packs of the lab in order, the version
    of each and the instances it reaches, the packs it could add, then each instance with what
    it receives and what was provisioned: one card per instance in the order they run, its
    steps folded into lines with the status of the last run (``provision_lines``).

    Packs have their own Git repositories (Packs page): nothing here reads the Git of the lab.
    """
    from apps.catalog.models import Pack
    from apps.labs.services import provision_lines
    from apps.labs.services.lab_packs import applied, instance_rows, version_rows
    from apps.operations.services.provision import (
        PROVISIONABLE,
        has_provisioning,
        peer_names,
        provisioned,
        run_blocker,
    )

    rows = version_rows(lab)
    chosen = {row["pack"].pk for row in rows}
    instances = []
    found = list(lab.stacks.select_related("stack", "lab"))
    names = {instance.name for instance in found}
    reads = {instance.name: peer_names(instance) for instance in found}
    by_name = {instance.name: instance for instance in found}
    # One card per instance in the order they run: one that reads the values of another after it.
    for name in provision_lines.run_order(list(by_name), reads):
        instance = by_name[name]
        receives = instance_rows(instance)
        own_steps = len(instance.stack.steps or [])
        start = own_steps + 1
        for row in receives:
            # The numbers the steps of each pack take in the sequence of the instance.
            row["start"], row["end"] = start, start + row["steps"] - 1
            start += row["steps"]
        runs = has_provisioning(instance)
        prov = provisioned(instance)
        blocks = provision_lines.blocks(
            instance.stack.slug,
            list(instance.stack.steps or []),
            [(pack.name, version.steps_for(instance.stack)) for pack, version in applied(instance)],
            prov["entries"],
        )
        instances.append(
            {
                "instance": instance,
                "receives": receives,
                "own_steps": own_steps,
                "total_steps": start - 1,
                "provisioned": prov,
                "blocks": blocks,
                "bar": provision_lines.bar(blocks),
                "orphans": provision_lines.orphans(prov["entries"], start - 1),
                "waits": [other for other in reads[name] if other in names],
                # Provision in the foot of its card.
                "runs": runs,
                "blocker": run_blocker(instance) if runs and can_write else "",
            }
        )
    started = [i["provisioned"]["run"]["started_at"] for i in instances if i["provisioned"]["run"]]
    return {
        "lab": lab,
        "can_write": can_write,
        "is_admin": is_admin,
        "pack_rows": rows,
        "available_packs": list(
            Pack.objects.exclude(pk__in=chosen).prefetch_related("for_stacks").order_by("name")
        ),
        "pack_instances": instances,
        # The last run of the lab, in the head of the Provisioning cards.
        "last_provisioned": max(started) if started else None,
        # The steps shown under the matrix: those of the first instance that failed.
        "steps_open": next(
            (item["instance"].pk for item in instances if item["provisioned"]["failed_at"]), None
        ),
        # Apply now: a running lab takes a change without a restart.
        "can_apply_packs": can_write and lab.state in PROVISIONABLE and bool(rows),
    }
