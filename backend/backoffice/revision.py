"""Cheap change token for live admin refresh.

Hashes the max id of every append-only ledger plus the PK-max of the
mutable tables and the singleton settings stamp. Each lookup is a single
indexed MAX on a primary key, so the query count is constant regardless of
row count and nothing is written on save paths.
"""

import hashlib

from django.db.models import Max

from common.models import AuditEvent
from ops.models import SiteSettings
from orders.models import Order, OrderStatusEvent
from products.models import Product, ProductVariant, StockMovement
from shipping.models import ShipmentEvent

# One MAX per ledger/model (7) plus the singleton SiteSettings read.
REVISION_QUERY_COUNT = 8


def _max_id(model):
    return model.objects.aggregate(max_id=Max("id"))["max_id"] or 0


def get_revision() -> str:
    settings_updated = (
        SiteSettings.objects.filter(pk=1).values_list("updated_at", flat=True).first()
    )
    parts = (
        _max_id(AuditEvent),
        _max_id(OrderStatusEvent),
        _max_id(ShipmentEvent),
        _max_id(StockMovement),
        _max_id(Order),
        _max_id(Product),
        _max_id(ProductVariant),
        settings_updated.isoformat() if settings_updated else "",
    )
    # sha256, not hash(): Python's string hash is salted per process.
    digest = hashlib.sha256("|".join(str(part) for part in parts).encode())
    return digest.hexdigest()
