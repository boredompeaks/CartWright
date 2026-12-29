"""Expose the resolved store timezone to templates."""

from django import template

from ..timezones import site_timezone_name

register = template.Library()


@register.simple_tag
def store_timezone_name():
    return site_timezone_name()
