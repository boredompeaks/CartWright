"""Celery tasks for the cart."""

from celery import shared_task

from .services import drain_sale_cleanups as drain


@shared_task(name="cart.tasks.drain_sale_cleanups")
def drain_sale_cleanups() -> None:
    drain()
