"""Proof receipts read API — ``/api/proofs`` and ``/api/proofs/artifact/{name}``.

Both routes are read-only and sit behind ``read_guard``. The summary reports the
``[verify.proof_gate]`` verdict on the configured receipt; the artifact route
serves only an artifact the currently verified receipt names, re-reading and
re-hashing its bytes on every request, under a fixed content-type allowlist and
``X-Content-Type-Options: nosniff``. Any other name answers 404.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from kew.serve.security import read_guard
from kew.service.proofs import (
    ARTIFACT_CONTENT_TYPES,
    ProofsDTO,
    proofs_summary,
    verified_artifact,
)

proofs_router = APIRouter(
    prefix="/api/proofs", tags=["proofs"], dependencies=[Depends(read_guard)]
)

_ARTIFACT_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; sandbox",
}


@proofs_router.get("", response_model=ProofsDTO)
def get_proofs(request: Request) -> ProofsDTO:
    """The proof gate's verdict on its receipt, or ``configured: false``."""
    return proofs_summary(request.app.state.config, request.app.state.repo_dir)


@proofs_router.get(
    "/artifact/{artifact_name:path}",
    response_class=Response,
    responses={
        200: {
            "content": {
                media: {} for media in sorted(set(ARTIFACT_CONTENT_TYPES.values()))
            },
            "description": "The artifact's bytes, matching the receipt's SHA-256.",
        },
        404: {"description": "No verified artifact by that name."},
    },
)
def get_proof_artifact(artifact_name: str, request: Request) -> Response:
    """Serve one artifact the verified receipt names, after re-verifying its bytes."""
    served = verified_artifact(
        request.app.state.config, request.app.state.repo_dir, artifact_name
    )
    if served is None:
        raise HTTPException(status_code=404, detail="no verified artifact by that name")
    return Response(
        content=served.body, media_type=served.media_type, headers=_ARTIFACT_HEADERS
    )
