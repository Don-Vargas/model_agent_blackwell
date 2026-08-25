# model-agent

A one-shot CLI tool that materializes AI models from MinIO object storage onto
local disk on the inference VM (`blackwell-inference`), for consumption by
local inference backends (currently vLLM; designed to extend to others).

It is the counterpart to [model-manager](../model-manager/README.md), which
runs on a separate `services-vm` and handles model discovery, normalization,
and the Hugging Face → MinIO pipeline. model-agent's job starts where
model-manager's ends: getting verified bytes from MinIO onto this machine's
disk, laid out the way a given backend expects.

## Table of Contents

- [Overview](#overview)
- [Architecture](#architecture)
- [Design Principles](#design-principles)
- [Installation](#installation)
- [Configuration](#configuration)
- [CLI Reference](#cli-reference)
- [Web UI](#web-ui)
- [Data Model](#data-model)
- [Serving to Continue (VS Code)](#serving-to-continue-vs-code)
- [Known Limitations](#known-limitations)
- [Future Improvements](#future-improvements)

## Overview

model-agent does three things:

1. **Syncs** artifacts for a given repo + backend combination
   (`sync`) — discovers the repo's structure via model-manager, ensures
   every needed artifact is downloaded and checksum-verified in MinIO, pulls
   the bytes to local disk into a content-addressed canonical store, and
   hardlinks them into a flat directory the backend can load directly.
2. **Tracks** everything it has materialized in a local SQLite registry
   (`list`), independent of model-manager's own database — so `list` and
   `remove` work even if model-manager or MinIO are briefly unreachable.
3. **Adopts** (`adopt`) a model file that already exists on disk (e.g. a
   ComfyUI checkpoint downloaded by hand) into the managed store, verifying
   it byte-for-byte against a fresh MinIO download before trusting it.

Every download and adopt is checksum-verified against what MinIO actually
serves — a size match alone is never sufficient. Any mismatch aborts loudly
rather than silently trusting an unverified file.

### Use Cases

- **Startup-script integration** — an inference service's launch script
  (e.g. `start-vllm.sh`) calls `sync` before starting the backend, and uses
  the printed path directly as the backend's `--model` argument.
- **Disk space management** — `list` shows every managed repo sorted by
  last use with total size, so you know what's safe to `remove`.
- **Folding in manual downloads** — `adopt` lets you bring an
  already-downloaded file under management without re-downloading it,
  as long as it verifies against the canonical MinIO copy.

## Architecture

```
┌────────────────────────────────────────────────────────────────┐
│                    Inference service startup                     │
│         (e.g. start-vllm.sh, ComfyUI launch script)               │
└───────────────────────────┬────────────────────────────────────┘
                             │ invokes
┌───────────────────────────▼────────────────────────────────────┐
│                      model-agent CLI                              │
│        list · remove · sync · adopt  (python3 -m app.cli)         │
└───────────────┬─────────────────────────────┬───────────────────┘
                 │                             │
┌────────────────▼──────────────┐   ┌──────────▼────────────────┐
│      Local SQLite registry     │   │   model-manager (HTTP)     │
│  registry.db — blob locations, │   │  discovery + download      │
│  sizes, checksums, pin state   │   │  triggering (services-vm)  │
└────────────────┬───────────────┘   └──────────┬────────────────┘
                 │                               │
┌────────────────▼───────────────────────────────▼────────────────┐
│                     Canonical blob store                          │
│              /opt/models/model-agent/blobs/<artifact_id>/         │
│         (content-addressed by artifact_id; hardlinked out)        │
└────────────────┬───────────────────────────────┬─────────────────┘
                 │ hardlink                        │ pulled from
┌────────────────▼───────────────┐   ┌─────────────▼──────────────┐
│  Backend placement directory   │   │           MinIO            │
│  /opt/models/vllm/<repo>/      │   │   S3-compatible storage     │
│  (flat, backend-specific)      │   │  (read-only creds for us)   │
└─────────────────────────────────┘   └──────────────────────────┘
```

## Design Principles

- **One-shot, not a daemon.** model-agent runs to completion and exits.
  It's invoked by each inference service's own startup script — nothing
  polls or runs continuously.
- **GPU exclusivity.** Only one inference service runs on the shared GPU
  at a time (though a single session may use multiple models). Backends
  are expected to be stopped before switching.
- **Hardlinks for zero-copy placement.** All inference service directories
  share one filesystem, so materializing a model into a backend's directory
  is a hardlink, not a copy — no duplicate disk usage per backend.
- **Manual eviction only.** `remove` is explicit and repo-scoped. Nothing
  is evicted automatically, so a model you're mid-experiment with never
  disappears on its own.
- **Checksums over trust.** Every artifact is verified against MinIO's
  computed SHA-256 after download, and `adopt` requires the same
  verification before an existing local file is trusted.

## Installation

### Prerequisites

- Docker & Docker Compose (`docker compose`, not the standalone binary)
- A reachable `model-manager` instance (`MODEL_MANAGER_URL`)
- A reachable MinIO endpoint with **read-only** credentials scoped to the
  `models` bucket (`s3:GetObject`, `s3:GetObjectVersion`, `s3:ListBucket`
  only — model-agent should never need write access)

### Start the service

```bash
cd /opt/ai/model-agent
docker compose up -d --build
docker compose ps
```

`compose.yml` uses `network_mode: bridge` so the container reaches
model-manager and MinIO via their LAN IPs rather than Docker service names
(they run on a different VM, `services-vm`, on the shared
`192.168.100.0/24` subnet via `vmbr0`).

## Configuration

Create a `.env` file in the project root:

```
MODEL_MANAGER_URL=http://192.168.100.143:8000
CACHE_ROOT=/opt/models/model-agent/blobs
REGISTRY_DB_PATH=/opt/models/model-agent/registry.db
MINIO_ENDPOINT=http://192.168.100.143:9000
MINIO_ACCESS_KEY=model-agent
MINIO_SECRET_KEY=<the read-only user's secret key>
```

`compose.yml` bind-mounts `/opt/models:/opt/models` — `CACHE_ROOT` and
`REGISTRY_DB_PATH` should live under that shared path so they persist
across container rebuilds and are visible to placement directories.

## CLI Reference

All commands run via `docker exec model-agent python3 -m app.cli <command>`.

### `list`

```bash
docker exec model-agent python3 -m app.cli list
```

Reads only the local registry — no network calls — so it works even if
model-manager or MinIO are unreachable. Shows every managed repo, most
recently used first, with total size, artifact count, and pin status.

### `sync`

```bash
docker exec model-agent python3 -m app.cli sync \
  --repo-id "Qwen/Qwen2.5-Coder-7B-Instruct" \
  --backend vllm \
  --placement-root /opt/models/vllm \
  [--unit-id <unit_id>]
```

1. Discovers the repo via `POST /repositories` on model-manager.
2. Selects the one `ModelUnit` eligible for the backend (currently vLLM
   accepts `monolithic` or `single_checkpoint` units). More than one
   candidate is a hard failure — pass `--unit-id` to disambiguate rather
   than have model-agent guess.
3. For each artifact: reuses it if already verified on disk (cache hit),
   otherwise triggers a MinIO download via model-manager, verifies the
   checksum, and streams the bytes locally with SHA-256 computed as it
   downloads.
4. Hardlinks every synced file into a flat directory:
   `<placement-root>/<repo_id with / replaced by -->/`.
5. Prints that directory's path to **stdout** (everything else goes to
   stderr) — a wrapper script can capture it directly as the backend's
   `--model` argument.

### `remove`

```bash
docker exec model-agent python3 -m app.cli remove --repo-id "<repo_id>" [--force]
```

Repo-scoped, not artifact-scoped — deletes every canonical blob belonging
to a repo and its registry entries. Refuses if anything is pinned unless
`--force`. Does **not** clean up hardlinks already placed in a backend's
directory (the inode persists until every link is removed) — those become
orphans the registry no longer tracks. Known v1 limitation; see below.

### `adopt`

```bash
docker exec model-agent python3 -m app.cli adopt \
  --local-path /opt/models/comfyui/checkpoints/sd_xl_base_1.0.safetensors \
  --repo-id "stabilityai/stable-diffusion-xl-base-1.0"
```

Matches the local file to a known artifact by filename, triggers a fresh
model-manager download to get an authoritative checksum, computes the
local file's SHA-256, and only on a match moves the file into the
canonical store and hardlinks it back to its original path — so whatever
was already reading from that path keeps working uninterrupted.

## Web UI

A lightweight Streamlit front-end (`app/webui.py`) wraps `list`, `remove`,
`sync`, and `adopt` for browser use, running as a separate
`model-agent-ui` service sharing the same registry, blobs, and `.env`:

```bash
docker compose up -d --build model-agent-ui
```

Open `http://<host>:8501`. Like model-manager, it has **no
authentication** — keep it on the internal LAN.

## Data Model

### `registry.db` schema

```sql
blobs (
    artifact_id     TEXT PRIMARY KEY,
    repo_id         TEXT NOT NULL,
    unit_id         TEXT NOT NULL,
    name            TEXT NOT NULL,
    canonical_path  TEXT NOT NULL,
    size_bytes      INTEGER,
    checksum        TEXT,
    created_at      TEXT NOT NULL,
    last_used_at    TEXT NOT NULL,
    pinned          INTEGER NOT NULL DEFAULT 0
)
```

This is model-agent's own source of truth, entirely independent of
model-manager's relational schema — it only records what's actually been
materialized on *this* disk.

## Serving to Continue (VS Code)

vLLM's OpenAI-compatible server (started via `start-vllm.sh`) can be used
directly as a Continue model provider. In `~/.continue/config.yaml`:

```yaml
models:
  - name: DeepSeek Coder V2 Lite
    provider: openai
    model: deepseek-ai/DeepSeek-Coder-V2-Lite-Instruct
    apiBase: http://<blackwell-ip>:8000/v1
    apiKey: not-needed
    roles: [chat, edit]
```

`model:` must match whatever `--served-model-name` vLLM is currently
running (set by `MODEL_NAME` in `start-vllm.sh`). Because only one model
is loaded on the GPU at a time, only the currently-running model will
actually respond — Continue will list any configured models regardless.

## Known Limitations

- **Container runs as root.** Neither `Dockerfile` nor `Dockerfile.ui`
  sets a `USER`, so every file model-agent writes under `/opt/models` is
  root-owned. This blocks host-side cleanup with a plain `rm` as a
  non-root user — a real operational papercut hit during a MinIO
  corruption recovery. Fix (not yet applied): add a non-root `USER` to
  both Dockerfiles matching the host's UID/GID.
- **`remove` doesn't clean up placed hardlinks.** Deleting a repo's
  canonical blobs doesn't touch any hardlink already placed in a backend's
  directory (e.g. `/opt/models/vllm/<repo>/`) — that copy becomes an
  orphan the registry no longer knows about. Automatic placement-tracking
  is a planned follow-up.
- **Shard-naming assumptions live in model-manager, not here**, but affect
  what `sync` sees: model-manager's normalizer must correctly group
  multi-file sharded checkpoints into one `monolithic` unit regardless of
  digit-padding conventions in shard filenames (e.g. `00001-of-00004` vs.
  `00001-of-000004`). If `sync` reports multiple ambiguous candidate units
  for what should be a single sharded model, check model-manager's
  `SHARD_PATTERN` regex first.
- **No authentication** on either the CLI's target (model-manager) or the
  Streamlit UI. Both are intended for an internal, trusted LAN only.

## Future Improvements

1. Non-root container user, to avoid root-owned files under `/opt/models`.
2. Placement-tracking so `remove` can also clean up hardlinks it placed.
3. Additional `--backend` entries in `BACKEND_UNIT_TYPES` (e.g. ComfyUI,
   PyTorch-based services) as those integrations are built out.
4. Automatic staleness detection — flag registry entries whose canonical
   file no longer exists on disk (e.g. removed outside model-agent).
