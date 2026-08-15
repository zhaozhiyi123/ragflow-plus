# Patent Agent parse-only HTTP contract

## Purpose

`POST /api/v1/parse-only` creates a short-lived physical extraction artifact for a single PDF. It does not create embeddings, datasets, Elasticsearch indices, or Elasticsearch documents.

## Request

The caller sends `multipart/form-data` with `file`, `source_sha256`, `physical_extraction_profile=mineru_pdf_v1`, and `parse_scope`. `parse_scope` is canonical JSON for `ParseRequestScope`; `X-Parse-Scope-Signature` is `hmac-sha256=<hex>` over its canonical UTF-8 bytes using `PATENT_AGENT_PARSE_SCOPE_SECRET`.

The scope contains `scope_version=patent-parse-scope-v1`, tenant, case, owner, corpus version, analysis version, reference patent, and source SHA-256. The API key tenant must equal `tenant_id` in the scope.

## Responses

Successful creation returns HTTP 201 and includes `status`, server-generated `artifact_id`, `content_sha256`, `envelope_sha256`, `scope_sha256`, `source_sha256`, `schema_version=patent-physical-extraction-v1`, `physical_extraction_profile=mineru_pdf_v1`, `upstream_commit=0c84e64c8dd8fe1d17988c1151e4dd817a96e60e`, `fork_patch_version=patent-agent-parse-only-v1`, and `expires_at`.

`GET /api/v1/parse-only/artifacts/{artifact_id}` and `DELETE /api/v1/parse-only/artifacts/{artifact_id}` require the same API key, canonical scope in `X-Parse-Scope`, and matching `X-Parse-Scope-Signature`. The download is the `PhysicalExtractionEnvelope`, containing the canonical `PhysicalExtractionContent` and its content hash. Delete is idempotent for an authorized scope.

`content_sha256` covers only canonical content. `envelope_sha256` covers the envelope and is expected to change when creation time changes. Artifacts use a shared TTL-backed store for 15 minutes; object keys are server-generated and never exposed. `PATENT_AGENT_PARSE_ONLY_STORE_DIR` may select the shared worker-visible store directory. Each atomic write creates a private `pe-*.tmp.lease` sidecar containing one non-payload sentinel byte before its temporary payload, then holds a real advisory lock on that descriptor through temporary creation, write, fsync, hardening, replace, and temporary-file cleanup. Writers use `fcntl.flock` on POSIX and `msvcrt.locking` on Windows and remove the sidecar when releasing the lease. The durable commit point is reached only after the destination JSON has been atomically replaced and successfully hardened. Before that point, storage and lease-cleanup errors fail the write. After that point on Windows, an immediate sidecar unlink still runs, but a sharing or lock violation caused by another open cleanup handle leaves the payload-free lease as a safe orphan instead of reversing the successful API result; other unlink failures remain errors. POSIX continues to unlink the lease while holding its lock. Sweepers open the same sidecar and probe its exclusive lock without blocking before making any age decision; lock contention marks the writer active regardless of mtime. After acquiring the probe lock, a sweeper removes a tmp/lease pair only when both files have passed the TTL, deleting the stale tmp while the probe lock is still held. A fresh unlocked lease therefore receives one TTL grace period for crash safety. Stale unlocked crash pairs, stale temporary files without a lease, and stale orphaned leases are removed within a later sweep after the TTL boundary.

On Linux/POSIX, the service requires the store directory to be a non-symlink directory owned by the service identity with mode `0700`, and artifact, temporary, and lease files with mode `0600`; it pins and revalidates the directory descriptor and uses no-follow, descriptor-relative file operations. It fails closed with `artifact_store_unavailable` if that validation or hardening cannot be applied. A custom shared mount must be mounted so that the configured path itself is a non-symlink directory owned by the service identity and its ACL permits only the service identity (and no host users, other tenants, or unrelated workers) to read it. On Windows, POSIX modes are not asserted; deployment must instead provision an equivalent private NTFS/share ACL for the service identity and all participating workers.

## Security and errors

Scope signatures and scope JSON are adapter-only inputs. They are not returned in artifacts. Invalid requests return a stable `code` and safe `message`; local paths, stack traces, and MinerU temporary paths are never returned.

Shared artifact-store failures return `artifact_store_unavailable` with HTTP 503 and `Artifact storage is temporarily unavailable.` (`解析产物存储暂不可用。`).

The SDK route initializes the store lazily, so a store initialization failure does not prevent application startup and is returned through the same HTTP 503 contract.
