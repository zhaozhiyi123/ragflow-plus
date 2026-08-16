# Patent Agent parse-only HTTP contract

## Purpose

`POST /api/v1/parse-only` creates a short-lived physical extraction artifact for a single PDF. It does not create embeddings, datasets, Elasticsearch indices, or Elasticsearch documents.

The production runtime is owned by the formal RAGFlow API image: the SDK route, service, and pure physical extractor all live under the Docker-copied `api/` package. The route does not import the separately deployed management backend. The legacy management parser imports the same pure extractor so `perform_parse()` and parse-only cannot drift to different physical parsing implementations.

## Request

The caller sends `multipart/form-data` with `file`, `source_sha256`, `physical_extraction_profile=mineru_pdf_v1`, and `parse_scope`. `parse_scope` is canonical JSON for `ParseRequestScope`; `X-Parse-Scope-Signature` is `hmac-sha256=<hex>` over its canonical UTF-8 bytes using `PATENT_AGENT_PARSE_SCOPE_SECRET`.

The scope contains `scope_version=patent-parse-scope-v1`, tenant, case, owner, corpus version, analysis version, reference patent, and source SHA-256. The API key tenant must equal `tenant_id` in the scope.

## Responses

Successful creation returns HTTP 201 and includes `status`, server-generated `artifact_id`, `content_sha256`, `envelope_sha256`, `scope_sha256`, `source_sha256`, `schema_version=patent-physical-extraction-v1`, `physical_extraction_profile=mineru_pdf_v1`, `upstream_commit=0c84e64c8dd8fe1d17988c1151e4dd817a96e60e`, `fork_patch_version=patent-agent-parse-only-v1`, and `expires_at`.

`GET /api/v1/parse-only/artifacts/{artifact_id}` and `DELETE /api/v1/parse-only/artifacts/{artifact_id}` require the same API key, canonical scope in `X-Parse-Scope`, and matching `X-Parse-Scope-Signature`. The download is the `PhysicalExtractionEnvelope`, containing the canonical `PhysicalExtractionContent` and its content hash. Delete is idempotent for an authorized scope.

`content_sha256` covers only canonical content. `envelope_sha256` covers the envelope and is expected to change when creation time changes. Artifact envelopes are stored for 15 minutes in the RAGFlow MinIO backend; `PATENT_AGENT_PARSE_ONLY_BUCKET` selects the dedicated bucket and defaults to `patent-agent-parse-only`. The service generates every `parse-only/{expires_epoch}/...` object key and never accepts or exposes a client path. The embedded expiry lets the janitor remove an expired orphan even if Redis metadata was lost.

Redis stores only scope-bound lifecycle metadata, hashes, expiry timestamps, tombstones, and a sorted expiry queue. It does not store extracted patent text. Active metadata has no Redis TTL and is removed by the janitor after the object transition, so a temporary janitor outage cannot erase the only cleanup reference. Metadata and its expiry-queue entry are changed in one Redis transaction.

Every HTTP worker can resolve the same artifact through shared MinIO and Redis. The production route starts one process-local daemon janitor which periodically consumes the shared expiry queue even when no HTTP request arrives and also scans expiry-encoded object keys for orphan cleanup. Delete and expiry first persist a scope-bound `cleanup_pending` tombstone containing the object key, then perform a fail-closed MinIO delete, and finally remove the key from the tombstone. A failed delete therefore remains retryable and cannot be reported as successful. GET and DELETE also run expiry cleanup before access. MinIO or Redis failures fail closed as `artifact_store_unavailable`.

An explicit `store_dir` remains only as an injected compatibility test backend for filesystem hardening regressions; the production route never selects it from an environment variable and never stores an envelope in the system temporary directory or a shared filesystem mount.

The formal API image installs the pinned `magic-pdf==1.3.12` MinerU runtime. Deployments must provision the matching MinerU model configuration and model cache used by the existing RAGFlow Plus parser before accepting parse-only traffic; missing parser assets fail through the stable `physical_extraction_failed` contract. Real model and PDF verification remains part of the frozen end-to-end smoke task.

## Security and errors

Scope signatures and scope JSON are adapter-only inputs. They are not returned in artifacts. Invalid requests return a stable `code` and safe `message`; local paths, stack traces, and MinerU temporary paths are never returned.

Shared artifact-store failures return `artifact_store_unavailable` with HTTP 503 and `Artifact storage is temporarily unavailable.` (`解析产物存储暂不可用。`).

The SDK route initializes object storage and Redis lazily and starts the janitor only after the first request, so initialization failure does not prevent application startup and is returned through the same HTTP 503 contract.
