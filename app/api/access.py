"""Optional access code for field tests on a public URL (e.g. a public Codespaces port).

Set VFW_ACCESS_CODE and every API call must send it, as the X-Access-Code header or a
?code= query parameter (used by recording links opened in a new tab). The pages themselves
stay public: they ask for the code once and keep it on the phone. Unset = open (local demo).
"""
import hmac
import os

from fastapi import Request
from fastapi.responses import JSONResponse

PUBLIC_PATHS = {"/", "/capture", "/live", "/workorders", "/ui/common.js", "/favicon.ico"}


def access_code() -> str:
    return os.getenv("VFW_ACCESS_CODE", "").strip()


async def require_access_code(request: Request, call_next):
    code = access_code()
    if not code or request.method == "OPTIONS" or request.url.path in PUBLIC_PATHS:
        return await call_next(request)
    given = request.headers.get("x-access-code") or request.query_params.get("code") or ""
    if not hmac.compare_digest(given.encode(), code.encode()):
        return JSONResponse({"detail": "Access code required (X-Access-Code header or ?code=)."}, status_code=401)
    return await call_next(request)
