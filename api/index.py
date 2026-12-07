"""Vercel serverless entrypoint.

vercel.json rewrites every request to this function. Vercel keeps the
original URL in rewrite headers, so restore it in the ASGI scope before
handing off to the FastAPI app — otherwise Starlette would only ever see
``/api/index`` and none of the gateway's routes would match.
"""

from __future__ import annotations

import os
import sys

# api/ sits one level below the project root where gateway.py lives.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from gateway import app as _fastapi_app  # noqa: E402

# Headers Vercel may expose the pre-rewrite path under, newest first.
_ORIGINAL_PATH_HEADERS = (
    b"x-vercel-original-pathname",
    b"x-vercel-forwarded-path",
    b"x-matched-path",
)


# A bare async function is unambiguously detected as an ASGI app by
# @vercel/python's WSGI/ASGI autodetection.
async def app(scope, receive, send):
    if scope["type"] == "http":
        headers = dict(scope.get("headers") or ())
        for name in _ORIGINAL_PATH_HEADERS:
            original = headers.get(name)
            if original:
                scope["path"] = original.decode("latin1")
                break
        # Vercel terminates TLS; make request.base_url emit https:// so
        # generated video_url links don't become mixed-content http://.
        if headers.get(b"x-forwarded-proto") == b"https":
            scope["scheme"] = "https"
    await _fastapi_app(scope, receive, send)
