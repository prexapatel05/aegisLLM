"""Postgres connection-string helpers.

Hosted Postgres (Neon and others) hands out URLs like
``postgresql://u:p@host/db?sslmode=require&channel_binding=require``.

* asyncpg understands ``sslmode`` but passes unknown parameters such as
  ``channel_binding`` to the server as settings, which the server rejects.
* SQLAlchemy's asyncpg dialect (used by Alembic) rejects ``sslmode`` outright; it
  wants ``connect_args={"ssl": ...}`` instead.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import SplitResult, parse_qsl, urlencode, urlsplit, urlunsplit

# libpq-only options that asyncpg would forward to the server as settings
_DROP = {"channel_binding", "gssencmode", "connect_timeout", "application_name"}


def _split(url: str) -> tuple[SplitResult, list[tuple[str, str]]]:
    parts = urlsplit(url)
    return parts, parse_qsl(parts.query, keep_blank_values=True)


def asyncpg_dsn(url: str) -> str:
    """The URL with the parameters asyncpg cannot handle removed."""
    parts, query = _split(url)
    kept = [(k, v) for k, v in query if k not in _DROP]
    return urlunsplit(parts._replace(query=urlencode(kept)))


def sqlalchemy_url(url: str) -> tuple[str, dict[str, Any]]:
    """(``postgresql+asyncpg://`` URL, connect_args) for SQLAlchemy / Alembic."""
    parts, query = _split(url)
    connect_args: dict[str, Any] = {}
    kept = []
    for k, v in query:
        if k == "sslmode":
            connect_args["ssl"] = v
        elif k not in _DROP:
            kept.append((k, v))
    scheme = parts.scheme
    if scheme in ("postgresql", "postgres"):
        scheme = "postgresql+asyncpg"
    return urlunsplit(parts._replace(scheme=scheme, query=urlencode(kept))), connect_args
