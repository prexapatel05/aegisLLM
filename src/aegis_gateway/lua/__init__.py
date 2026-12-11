"""Lua scripts, loaded once per process with ``register_script``."""

from importlib.resources import files


def load(name: str) -> str:
    return files(__package__).joinpath(name).read_text(encoding="utf-8")
