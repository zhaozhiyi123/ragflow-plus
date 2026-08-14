# Patent Agent parse-only HTTP contract

## Purpose

`POST /api/v1/parse-only` creates a short-lived physical extraction artifact for a single PDF. It does not create embeddings, datasets, Elasticsearch indices, or Elasticsearch documents.

## Request

The caller sends `multipart/form-data` with `file`, `source_sha256`, `physical_extraction_profile=mineru_pdf_v1`, and `parse_scope`. `parse_scope` is canonical JSON for `ParseRequestScope`; `X-Parse-Scope-Signature` is `hmac-sha256=<hex>` over its canonical UTF-8 bytes using `PATENT_AGENT_PARSE_SCOPE_SECRET`.

The scope contains `scope_version=patent-parse-scope-v1`, tenant, case, owner, corpus version, analysis version, reference patent, and source SHA-256. The API key tenant must equal `tenant_id` in the scope.

## Responses

Successful creation returns HTTP 201 and includes `status`, server-generated `artifact_id`, `content_sha256`, `envelope_sha256`, `scope_sha256`, `source_sha256`, `schema_version=patent-physical-extraction-v1`, `physical_extraction_profile=mineru_pdf_v1`, `upstream_commit=0c84e64c8dd8fe1d17988c1151e4dd817a96e60e`, `fork_patch_version=patent-agent-parse-only-v1`, and `expires_at`.

`GET /api/v1/parse-only/artifacts/{artifact_id}` and `DELETE /api/v1/parse-only/artifacts/{artifact_id}` require the same API key, canonical scope in `X-Parse-Scope`, and matching `X-Parse-Scope-Signature`. The download is the `PhysicalExtractionEnvelope`, containing the canonical `PhysicalExtractionContent` and its content hash. Delete is idempotent for an authorized scope.

`content_sha256` covers only canonical content. `envelope_sha256` covers the envelope and is expected to change when creation time changes. Artifacts use a shared TTL-backed store for 15 minutes; object keys are server-generated and never exposed. `PATENT_AGENT_PARSE_ONLY_STORE_DIR` may select the shared worker-visible store directory.

## Security and errors

Scope signatures and scope JSON are adapter-only inputs. They are not returned in artifacts. Invalid requests return a stable `code` and safe `message`; local paths, stack traces, and MinerU temporary paths are never returned.
