"""Short-lived, scope-bound patent physical extraction artifacts."""

import hashlib
import hmac
import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Literal

from pydantic import BaseModel, VERSION


UPSTREAM_COMMIT = "0c84e64c8dd8fe1d17988c1151e4dd817a96e60e"
FORK_PATCH_VERSION = "patent-agent-parse-only-v1"
SCHEMA_VERSION = "patent-physical-extraction-v1"
PHYSICAL_EXTRACTION_PROFILE = "mineru_pdf_v1"


if VERSION.startswith("2"):
    from pydantic import ConfigDict

    class _ContractModel(BaseModel):
        model_config = ConfigDict(extra="forbid")
else:
    class _ContractModel(BaseModel):
        class Config:
            extra = "forbid"


class ParseRequestScope(_ContractModel):
    scope_version: Literal["patent-parse-scope-v1"]
    tenant_id: str
    case_id: str
    owner_id: str
    case_corpus_version_id: str
    case_analysis_version_id: str
    reference_patent_id: str
    source_sha256: str


class PhysicalPage(_ContractModel):
    page_index: int


class PhysicalBlock(_ContractModel):
    block_id: str
    page_index: int
    block_type: str
    text: str
    bbox: list[float]
    reading_order: int


class PhysicalExtractionContent(_ContractModel):
    schema_version: Literal["patent-physical-extraction-v1"]
    source_sha256: str
    physical_extraction_profile: Literal["mineru_pdf_v1"]
    pages: list[PhysicalPage]
    blocks: list[PhysicalBlock]


class PhysicalExtractionEnvelope(_ContractModel):
    content: PhysicalExtractionContent
    content_sha256: str
    scope_sha256: str
    created_at: datetime


class ParseOnlyContractError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _model_dump(value: BaseModel) -> dict[str, Any]:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return value.dict()


def _model_validate(model: type[BaseModel], value: Any) -> BaseModel:
    if hasattr(model, "model_validate"):
        return model.model_validate(value)
    return model.parse_obj(value)


def canonical_json(value: Any) -> bytes:
    if isinstance(value, BaseModel):
        value = _model_dump(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=_json_default).encode("utf-8")


def _json_default(value: Any) -> str:
    if isinstance(value, datetime):
        return _isoformat(value)
    raise TypeError(f"Unsupported canonical JSON type: {type(value)!r}")


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _isoformat(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _secret() -> bytes:
    value = os.environ.get("PATENT_AGENT_PARSE_SCOPE_SECRET")
    if not value:
        raise ParseOnlyContractError("parse_scope_secret_unavailable")
    return value.encode("utf-8")


def sign_scope(canonical_scope: bytes, secret: bytes | None = None) -> str:
    secret = secret or _secret()
    return "hmac-sha256=" + hmac.new(secret, canonical_scope, hashlib.sha256).hexdigest()


class ParseOnlyService:
    """Keeps parse-only artifacts in process memory until their TTL expires."""

    def __init__(
        self,
        physical_parser: Callable[[bytes], dict[str, Any]] | None = None,
        clock: Callable[[], datetime] | None = None,
        artifact_ttl: timedelta = timedelta(minutes=15),
    ):
        self._physical_parser = physical_parser or self._parse_pdf_physical
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._artifact_ttl = artifact_ttl
        self._artifacts: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _parse_pdf_physical(file_bytes: bytes) -> dict[str, Any]:
        from .document_parser import extract_pdf_physical

        return extract_pdf_physical(file_bytes)

    def create_artifact(
        self,
        *,
        filename: str,
        file_bytes: bytes,
        source_sha256: str,
        physical_extraction_profile: str,
        parse_scope: dict[str, Any],
        scope_signature: str,
        expected_content_sha256: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        request_scope, scope_sha256 = self._validate_scope(parse_scope, scope_signature, tenant_id)
        if physical_extraction_profile != PHYSICAL_EXTRACTION_PROFILE:
            raise ParseOnlyContractError("invalid_physical_extraction_profile")
        if not filename.lower().endswith(".pdf") or not file_bytes.startswith(b"%PDF-"):
            raise ParseOnlyContractError("invalid_file")
        actual_source_sha256 = _sha256(file_bytes)
        if source_sha256 != actual_source_sha256 or request_scope.source_sha256 != actual_source_sha256:
            raise ParseOnlyContractError("invalid_source_sha256")

        try:
            physical_result = self._physical_parser(file_bytes)
        except Exception as exc:
            raise ParseOnlyContractError("physical_extraction_failed") from exc
        try:
            content = _model_validate(
                PhysicalExtractionContent,
                {
                    "schema_version": SCHEMA_VERSION,
                    "source_sha256": actual_source_sha256,
                    "physical_extraction_profile": physical_extraction_profile,
                    "pages": physical_result["pages"],
                    "blocks": physical_result["blocks"],
                },
            )
        except Exception as exc:
            raise ParseOnlyContractError("physical_extraction_failed") from exc
        content_sha256 = _sha256(canonical_json(content))
        if expected_content_sha256 is not None and expected_content_sha256 != content_sha256:
            raise ParseOnlyContractError("invalid_content_sha256")

        created_at = self._clock()
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        envelope = PhysicalExtractionEnvelope(content=content, content_sha256=content_sha256, scope_sha256=scope_sha256, created_at=created_at)
        artifact_id = f"pe-{uuid.uuid4().hex[:26].upper()}"
        expires_at = created_at + self._artifact_ttl
        self._artifacts[artifact_id] = {
            "object_key": f"parse-only/{uuid.uuid4().hex}",
            "scope_sha256": scope_sha256,
            "envelope": envelope,
            "envelope_sha256": _sha256(canonical_json(envelope)),
            "expires_at": expires_at,
        }
        return self._summary(artifact_id, self._artifacts[artifact_id])

    def get_artifact(self, artifact_id: str, parse_scope: dict[str, Any], scope_signature: str, tenant_id: str | None = None) -> dict[str, Any]:
        _, scope_sha256 = self._validate_scope(parse_scope, scope_signature, tenant_id)
        artifact = self._get_authorized_artifact(artifact_id, scope_sha256)
        return _model_dump(artifact["envelope"])

    def delete_artifact(self, artifact_id: str, parse_scope: dict[str, Any], scope_signature: str, tenant_id: str | None = None) -> dict[str, str]:
        _, scope_sha256 = self._validate_scope(parse_scope, scope_signature, tenant_id)
        artifact = self._artifacts.get(artifact_id)
        if artifact is not None:
            if not hmac.compare_digest(artifact["scope_sha256"], scope_sha256):
                raise ParseOnlyContractError("scope_mismatch")
            self._artifacts.pop(artifact_id, None)
        return {"status": "deleted", "artifact_id": artifact_id}

    def _validate_scope(self, parse_scope: dict[str, Any], scope_signature: str, tenant_id: str | None) -> tuple[ParseRequestScope, str]:
        try:
            request_scope = _model_validate(ParseRequestScope, parse_scope)
        except Exception as exc:
            raise ParseOnlyContractError("invalid_parse_scope") from exc
        canonical_scope = canonical_json(request_scope)
        if not hmac.compare_digest(sign_scope(canonical_scope), scope_signature or ""):
            raise ParseOnlyContractError("invalid_scope_signature")
        if tenant_id is not None and not hmac.compare_digest(request_scope.tenant_id, tenant_id):
            raise ParseOnlyContractError("scope_mismatch")
        return request_scope, _sha256(canonical_scope)

    def _get_authorized_artifact(self, artifact_id: str, scope_sha256: str) -> dict[str, Any]:
        artifact = self._artifacts.get(artifact_id)
        if artifact is None:
            raise ParseOnlyContractError("artifact_not_found")
        if not hmac.compare_digest(artifact["scope_sha256"], scope_sha256):
            raise ParseOnlyContractError("scope_mismatch")
        if self._clock() >= artifact["expires_at"]:
            self._artifacts.pop(artifact_id, None)
            raise ParseOnlyContractError("artifact_expired")
        return artifact

    @staticmethod
    def _summary(artifact_id: str, artifact: dict[str, Any]) -> dict[str, Any]:
        envelope = artifact["envelope"]
        return {
            "status": "succeeded",
            "artifact_id": artifact_id,
            "content_sha256": envelope.content_sha256,
            "envelope_sha256": artifact["envelope_sha256"],
            "scope_sha256": envelope.scope_sha256,
            "source_sha256": envelope.content.source_sha256,
            "schema_version": SCHEMA_VERSION,
            "physical_extraction_profile": PHYSICAL_EXTRACTION_PROFILE,
            "upstream_commit": UPSTREAM_COMMIT,
            "fork_patch_version": FORK_PATCH_VERSION,
            "expires_at": _isoformat(artifact["expires_at"]),
        }
