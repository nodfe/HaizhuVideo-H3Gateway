"""ASGI entrypoint for platforms that start with ``uvicorn main:app``."""

from gateway import app

__all__ = ["app"]
