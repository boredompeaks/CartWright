"""The orders CSV export."""

from django.contrib import admin

from backoffice.export import EXPORT_CHUNK_SIZE, csv_stream_response
from backoffice.timezones import format_export_datetime, fresh_site_timezone


class CsvExportMixin:
    """Export selected orders."""

    @admin.action(description="Export selected to CSV")
    def export_csv(self, request, queryset):
        # Snapshot the store timezone once per export, never per row.
        export_tz = fresh_site_timezone()

        def rows():
            orders = queryset.select_related("user", "coupon").iterator(
                chunk_size=EXPORT_CHUNK_SIZE
            )
            for order in orders:
                yield [
                    order.id,
                    # `customer_name` resolves the guest's email, so exporting a
                    # mixed queue cannot raise on guest orders.
                    order.customer_name,
                    order.status,
                    order.total_amount,
                    order.discount_amount,
                    order.coupon or "",
                    format_export_datetime(order.created_at, export_tz),
                ]

        return csv_stream_response(
            filename="orders.csv",
            header=[
                "id",
                "customer",
                "status",
                "total",
                "discount",
                "coupon",
                "created_at",
            ],
            rows=rows(),
        )
