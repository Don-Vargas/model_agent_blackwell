"""
api.py — FastAPI wrapper around model-agent's core operations (list, sync,
adopt, remove), for driving model-agent from HTTP instead of the CLI.

Runs as its own service (see Dockerfile.api / compose.yml) so the original
one-shot CLI container used by inference startup scripts (start-vllm.sh
etc.) is untouched. Both entry points call the exact same underlying
app.* functions — there is no duplicated logic here.
"""

import os
from typing import Optional

import httpx
from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel

from app.adopt import AdoptError, adopt as adopt_fn
from app.registry import Registry
from app.remove_cmd import RemoveError, remove_repo
from app.sync import BACKEND_UNIT_TYPES, SyncError, sync as sync_fn

MODEL_MANAGER_URL = os.environ["MODEL_MANAGER_URL"]
CACHE_ROOT = os.environ["CACHE_ROOT"]
REGISTRY_DB_PATH = os.environ["REGISTRY_DB_PATH"]
MINIO_ENDPOINT = os.environ["MINIO_ENDPOINT"]
MINIO_ACCESS_KEY = os.environ["MINIO_ACCESS_KEY"]
MINIO_SECRET_KEY = os.environ["MINIO_SECRET_KEY"]

app = FastAPI(title="model-agent API", version="0.1.0")


@app.get("/health")
def health():
    return {"status": "ok", "service": "model-agent-api"}


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------

@app.get("/repos")
def list_repos_endpoint():
    registry = Registry(REGISTRY_DB_PATH)
    return registry.list_repos_summary()


# ---------------------------------------------------------------------------
# sync
# ---------------------------------------------------------------------------

class SyncRequest(BaseModel):
    repo_id: str
    backend: str
    placement_root: str
    unit_id: Optional[str] = None


@app.post("/sync")
def sync_endpoint(req: SyncRequest):
    if req.backend not in BACKEND_UNIT_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"unknown backend '{req.backend}'. Known: {sorted(BACKEND_UNIT_TYPES)}",
        )
    try:
        target_dir = sync_fn(
            repo_id=req.repo_id,
            backend=req.backend,
            model_manager_url=MODEL_MANAGER_URL,
            cache_root=CACHE_ROOT,
            registry_db_path=REGISTRY_DB_PATH,
            placement_root=req.placement_root,
            minio_endpoint=MINIO_ENDPOINT,
            minio_access_key=MINIO_ACCESS_KEY,
            minio_secret_key=MINIO_SECRET_KEY,
            unit_id=req.unit_id,
        )
    except SyncError as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    return {"repo_id": req.repo_id, "model_path": str(target_dir)}


# ---------------------------------------------------------------------------
# adopt
# ---------------------------------------------------------------------------

class AdoptRequest(BaseModel):
    local_path: str
    repo_id: str


@app.post("/adopt")
def adopt_endpoint(req: AdoptRequest):
    try:
        adopt_fn(
            local_path=req.local_path,
            repo_id=req.repo_id,
            model_manager_url=MODEL_MANAGER_URL,
            cache_root=CACHE_ROOT,
            registry_db_path=REGISTRY_DB_PATH,
        )
    except AdoptError as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    return {"repo_id": req.repo_id, "local_path": req.local_path, "status": "adopted"}


# ---------------------------------------------------------------------------
# remove — full teardown: local blobs + placements, optionally cascading
# to model-manager (DB + MinIO) in the same call.
# ---------------------------------------------------------------------------

@app.delete("/repos/{repo_id:path}")
def remove_repo_endpoint(
    repo_id: str,
    force: bool = Query(
        False, description="Remove even if pinned, or if the model-manager cascade has errors"
    ),
    cascade: bool = Query(
        True, description="Also delete the repo from model-manager (DB + MinIO) in this call"
    ),
):
    result = {"repo_id": repo_id}

    try:
        remove_repo(repo_id=repo_id, registry_db_path=REGISTRY_DB_PATH, force=force)
        result["local"] = "removed"
    except RemoveError as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    if cascade:
        try:
            resp = httpx.delete(
                f"{MODEL_MANAGER_URL}/repositories/{repo_id}",
                params={"force": str(force).lower()},
                timeout=120.0,
            )
            if resp.status_code == 404:
                result["model_manager"] = "not found (already removed, or never synced through model-manager)"
            elif resp.status_code >= 400:
                result["model_manager"] = f"error: {resp.status_code} {resp.text}"
            else:
                result["model_manager"] = resp.json()
        except httpx.HTTPError as exc:
            result["model_manager"] = f"unreachable: {exc}"

    return result