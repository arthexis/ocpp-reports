"""HTTP adapter for the existing Reports collector, never the replication feed."""
from __future__ import annotations

import sqlite3
import tempfile
import gzip
import tarfile
import zipfile
import zlib
from fastapi import Header, HTTPException, Request, Response
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import diagnostic_archive as archive
from . import diagnostic_requests as reservations
from .diagnostic_body import receive_body, validate_archive


class ReserveRequest(BaseModel):
    source_id: str = Field(min_length=1,max_length=128)
    cp: str = Field(min_length=1,max_length=96)
    request_id: str = Field(min_length=32,max_length=32)


def reject(error):
    raise HTTPException(error.status, "Diagnostic request rejected", headers={"Cache-Control":"no-store"}) from None


def install_routes(app, warehouse, credentials):
    @app.post("/api/diagnostics/requests")
    def reserve(query: ReserveRequest, response: Response, authorization: str | None = Header(default=None)):
        response.headers["Cache-Control"] = "no-store"
        try:
            return reservations.reserve(archive.DEFAULT_ARCHIVE,warehouse,credentials,
                                        query.source_id,query.cp,query.request_id,authorization)
        except reservations.Rejected as exc:
            reject(exc)
        except (sqlite3.Error,OSError):
            raise HTTPException(503,"Diagnostic reservation unavailable") from None

    @app.api_route("/api/diagnostics/requests/{request_id}",methods=["GET","DELETE"])
    def status(request_id: str, source_id: str, request: Request, response: Response,
               authorization: str | None = Header(default=None)):
        response.headers["Cache-Control"] = "no-store"
        try:
            return reservations.status(archive.DEFAULT_ARCHIVE,warehouse,credentials,
                                       source_id,request_id,authorization,revoke=request.method=="DELETE")
        except reservations.Rejected as exc:
            reject(exc)
        except (sqlite3.Error,OSError):
            raise HTTPException(503,"Diagnostic status unavailable") from None

    @app.api_route("/api/diagnostics/uploads/{cap}/{suffix:path}",methods=["POST","PUT"])
    async def upload(cap: str, suffix: str, request: Request):
        root = archive.DEFAULT_ARCHIVE
        if request.url.query or not reservations.PATH.fullmatch(suffix):
            raise HTTPException(404,"Diagnostic request rejected")
        claimed = None
        try:
            claimed = await run_in_threadpool(reservations.claim,root,warehouse,credentials,cap)
            with tempfile.TemporaryFile(dir=root) as target:
                await receive_body(request,target)
                def publish():
                    validate_archive(target)
                    return archive.store(root,claimed[0],claimed[1],"upload.bin",target,
                                         commit_hook=reservations.finalize(warehouse,credentials,claimed))
                await run_in_threadpool(publish)
            return Response(status_code=201,headers={"Cache-Control":"no-store"})
        except reservations.Rejected as exc:
            reject(exc)
        except TimeoutError:
            raise HTTPException(408,"Diagnostic upload timed out") from None
        except (gzip.BadGzipFile,tarfile.TarError,zipfile.BadZipFile,zlib.error,EOFError,ValueError):
            raise HTTPException(400,"Invalid diagnostic archive") from None
        except (sqlite3.Error,OSError):
            raise HTTPException(503,"Diagnostic storage unavailable") from None
        except Exception:
            # Untrusted parser exceptions can contain capability paths or names.
            raise HTTPException(400,"Invalid diagnostic archive") from None
        finally:
            if claimed:
                try:
                    await run_in_threadpool(reservations.release,root,claimed)
                except (sqlite3.Error,OSError):
                    pass
