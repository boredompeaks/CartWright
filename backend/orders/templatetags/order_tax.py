"""Tax lines around the plain-text emails' ``Total:``; empty on untaxed orders."""

from django import template

register = template.Library()


def _component_lines(order):
    return [
        f"{c.tax_kind.upper()} ({c.rate}%): {c.amount} {c.currency}"
        for c in order.tax_components()
    ]


@register.filter
def tax_before_total(order):
    """Exclusive tax: the lines that add up to the total."""
    if not getattr(order, "tax_amount", None) or order.tax_inclusive:
        return ""
    subtotal = sum(item.subtotal for item in order.items.all())
    lines = [f"Subtotal: {subtotal} {order.currency}"]
    if order.discount_amount:
        lines.append(f"Discount: -{order.discount_amount} {order.currency}")
    lines.append(f"Shipping: {order.shipping_amount} {order.currency}")
    return "".join(f"{line}\n" for line in lines + _component_lines(order))


@register.filter
def tax_after_total(order):
    """Inclusive tax: a note, never another amount to add."""
    if not getattr(order, "tax_amount", None) or not order.tax_inclusive:
        return ""
    lines = ["The total includes tax:", *_component_lines(order)]
    return "".join(f"\n{line}" for line in lines)
