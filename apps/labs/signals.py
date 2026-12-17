"""Signals the labs app sends."""

from django.dispatch import Signal

#: Sent by ``Lab.transition_to`` after the new state is stored (kwargs: ``lab``, ``state``).
#: ``transition_to`` writes with ``QuerySet.update``, which sends no ``post_save``.
lab_state_changed = Signal()

#: Sent when the statuses of a lab's forwards change in bulk (kwargs: ``lab``): the result of a
#: deployment (``operations.lab_results``) or the settling after a stop
#: (``labs.services.forwards.settle_stopped``). Both write with ``QuerySet.update``.
forwards_settled = Signal()
