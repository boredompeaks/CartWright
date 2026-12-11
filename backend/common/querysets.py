"""QuerySet guards shared by append-only ledger models.

A model's ``save()``/``delete()`` overrides only cover instance writes.
``QuerySet.update()``, ``QuerySet.delete()``, ``bulk_create()`` and
``bulk_update()`` issue SQL without calling those methods; ``bulk_update()``
reaches ``update()`` inside ``atomic(savepoint=False)``, so a refusal raised
there would poison the caller's transaction. These overrides refuse all four
paths up front with a ``ValueError`` before any SQL is issued.

Django's deletion collector applies ``ON DELETE SET_NULL`` through the model's
plain ``_base_manager``. Keep that manager unguarded (do not point
``Meta.base_manager_name`` at this queryset) so deleting a referenced user or
order can still clear the ledger's FK while the row itself survives.
"""

from django.db import models


class AppendOnlyQuerySet(models.QuerySet):
    """Refuse every bulk write path for an append-only ledger.

    The instance guards stay as the backstop for a single object; this closes
    the queryset paths a caller can otherwise use to rewrite or remove a row.
    """

    def _refusal(self, action):
        return f"{self.model.__name__} rows are append-only: {action} is forbidden."

    def update(self, **kwargs):
        raise ValueError(self._refusal("updating an existing row"))

    def delete(self):
        raise ValueError(self._refusal("deleting a row"))

    def bulk_create(self, objs, **kwargs):
        raise ValueError(self._refusal("bulk-creating rows"))

    def bulk_update(self, objs, fields, batch_size=None):
        raise ValueError(self._refusal("updating existing rows in bulk"))
