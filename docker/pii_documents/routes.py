"""Local Files API. Use the same key authentication as the LiteLLM proxy."""
import asyncio
from contextlib import asynccontextmanager
import hashlib
import logging
from pathlib import Path
import tempfile

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from litellm.exceptions import BlockedPiiEntityError
from starlette.datastructures import UploadFile

from .contracts import Reject
from .pipeline import identify, MIME

log = logging.getLogger("pii.files")


def principal(auth):
    key = getattr(auth, "api_key", None)
    if not key:
        raise Reject("file_auth_required", 403)
    return hashlib.sha256(str(key).encode()).hexdigest()


@asynccontextmanager
async def checked(action):
    try:
        yield
    except Reject as exc:
        log.warning("pii_file action=%s denied=%s status=%s", action, exc.reason, exc.status)
        raise HTTPException(exc.status, exc.reason) from None
    except BlockedPiiEntityError:
        # The prompt accompanying a file goes through LiteLLM's text guard.
        log.warning("pii_file action=%s denied=blocked_entity status=400", action)
        raise HTTPException(400, "blocked_entity") from None
    except TimeoutError:
        raise HTTPException(504, "file_timeout") from None
    except HTTPException:
        raise
    except Exception as exc:
        log.error("pii_file action=%s failure=%s", action, type(exc).__name__)
        raise HTTPException(503, "file_processing_failed") from None


def install(app, gateway):
    from litellm.proxy.auth.user_api_key_auth import user_api_key_auth

    if getattr(app.state, "pii_files", None):
        return
    router = APIRouter()
    auth = Depends(user_api_key_auth)

    @router.post("/v1/files")
    @router.post("/files")
    async def upload(request: Request, key=auth):
        async with checked("upload"), asyncio.timeout(120):
            owner = principal(key)
            limit = gateway.policy.max_bytes
            length = request.headers.get("content-length", "")
            if not length.isdecimal() or request.headers.get("transfer-encoding"):
                raise Reject("file_length_required", 411)
            if int(length) > limit + 65536:
                raise Reject("file_limit", 413)
            async with request.form(max_files=1, max_fields=1, max_part_size=65536) as form:
                file = form.get("file")
                purpose = form.get("purpose", "user_data")
                if not isinstance(file, UploadFile) or purpose not in ("assistants", "user_data"):
                    raise Reject("unsupported_upload")
                if file.size > limit:
                    raise Reject("file_limit", 413)
                ext = identify(file.filename, file.content_type)
                with tempfile.TemporaryDirectory() as work:
                    path = Path(work) / "upload"
                    with path.open("wb") as target:
                        while chunk := await file.read(1 << 20):
                            target.write(chunk)
                    await gateway.process([(path, ext)], Path(work), owner, {}, "upload")
                    fid = await asyncio.to_thread(gateway.store.put, owner, path, ext)
                    item = await asyncio.to_thread(gateway.store.lookup, owner, fid)
                    return dict(id=fid, object="file", bytes=item.size, created_at=item.created,
                                filename="document." + ext, purpose=purpose, status="processed")

    @router.get("/v1/files/{fid}/content")
    @router.get("/files/{fid}/content")
    async def download(fid: str, key=auth):
        async with checked("download"):
            item = await asyncio.to_thread(gateway.store.lookup, principal(key), fid)
            return FileResponse(item.path, filename="document." + item.ext,
                                media_type=MIME.get(item.ext, "text/plain"),
                                headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})

    @router.delete("/v1/files/{fid}")
    @router.delete("/files/{fid}")
    async def delete(fid: str, key=auth):
        async with checked("delete"):
            await asyncio.to_thread(gateway.store.delete, principal(key), fid)
            return dict(id=fid, object="file", deleted=True)

    @router.api_route("/{prefix:path}/containers/{cid}/files/{rest:path}", methods=["GET", "POST", "DELETE"])
    @router.api_route("/{prefix:path}/files/{fid:path}/content", methods=["GET"])
    @router.api_route("/{provider}/v1/files", methods=["POST"])
    async def unavailable():
        raise HTTPException(400, "unsupported_file_route")

    # Guardrail initialization runs in the proxy lifespan, after the stock
    # file routes are registered. Those hooks only receive metadata.
    app.router.routes[0:0] = router.routes
    app.state.pii_files = gateway
