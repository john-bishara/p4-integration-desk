"""Shared enums with no ORM dependency."""

from enum import StrEnum


class Role(StrEnum):
    admin = "admin"
    engineer = "engineer"
    viewer = "viewer"
