"""Short-lived, scope-bound patent physical extraction artifacts."""

import hashlib
import hmac
import json
import logging
import math
import os
import stat
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, field_validator


UPSTREAM_COMMIT = "0c84e64c8dd8fe1d17988c1151e4dd817a96e60e"
FORK_PATCH_VERSION = "patent-agent-parse-only-v1"
SCHEMA_VERSION = "patent-physical-extraction-v1"
PHYSICAL_EXTRACTION_PROFILE = "mineru_pdf_v1"
ARTIFACT_STORE_UNAVAILABLE = "artifact_store_unavailable"


class _ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, protected_namespaces=())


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

    @field_validator("bbox")
    @classmethod
    def validate_finite_bbox(cls, value: list[float]) -> list[float]:
        if not all(math.isfinite(coordinate) for coordinate in value):
            raise ValueError("bbox coordinates must be finite")
        return value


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


def _model_dump_for_canonical_json(value: BaseModel) -> dict[str, Any]:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="python")
    return value.dict()


def _model_validate(model: type[BaseModel], value: Any) -> BaseModel:
    if hasattr(model, "model_validate"):
        return model.model_validate(value)
    return model.parse_obj(value)


def canonical_json(value: Any) -> bytes:
    if isinstance(value, BaseModel):
        value = _model_dump_for_canonical_json(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=_json_default, allow_nan=False).encode("utf-8")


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


class StrictMinioParseOnlyObjectStorage:
    """Fail-closed MinIO operations for confidential short-lived artifacts."""

    def __init__(self, client=None):
        if client is None:
            from rag.utils.storage_factory import STORAGE_IMPL, STORAGE_IMPL_TYPE

            if STORAGE_IMPL_TYPE != "MINIO" or getattr(STORAGE_IMPL, "conn", None) is None:
                raise ParseOnlyContractError(ARTIFACT_STORE_UNAVAILABLE)
            client = STORAGE_IMPL.conn
        self._client = client

    def put(self, bucket: str, object_key: str, payload: bytes) -> None:
        if not self._client.bucket_exists(bucket):
            self._client.make_bucket(bucket)
        self._client.put_object(bucket, object_key, BytesIO(payload), len(payload), content_type="application/json")

    def get(self, bucket: str, object_key: str) -> bytes | None:
        try:
            response = self._client.get_object(bucket, object_key)
        except Exception as exc:
            if self._is_missing(exc):
                return None
            raise
        try:
            return response.read()
        finally:
            response.close()
            release = getattr(response, "release_conn", None)
            if release:
                release()

    def rm(self, bucket: str, object_key: str) -> None:
        self._client.remove_object(bucket, object_key)

    def obj_exist(self, bucket: str, object_key: str) -> bool:
        try:
            self._client.stat_object(bucket, object_key)
            return True
        except Exception as exc:
            if self._is_missing(exc):
                return False
            raise

    def expired_keys(self, bucket: str, now: datetime) -> list[str]:
        try:
            if not self._client.bucket_exists(bucket):
                return []
            keys = []
            for item in self._client.list_objects(bucket, prefix="parse-only/", recursive=True):
                object_key = item.object_name
                expires_at = _expiry_from_object_key(object_key)
                if expires_at is not None and expires_at <= now:
                    keys.append(object_key)
            return keys
        except Exception:
            raise

    @staticmethod
    def _is_missing(exc: Exception) -> bool:
        return getattr(exc, "code", None) in {"NoSuchKey", "NoSuchBucket", "ResourceNotFound", "NoSuchObject"}


def _expiry_from_object_key(object_key: str) -> datetime | None:
    parts = object_key.split("/")
    if len(parts) != 3 or parts[0] != "parse-only":
        return None
    try:
        return datetime.fromtimestamp(int(parts[1]), timezone.utc)
    except (OverflowError, ValueError):
        return None


def _default_object_storage():
    return StrictMinioParseOnlyObjectStorage()


class RedisParseOnlyMetadataStore:
    """Shared lifecycle metadata and expiry queue; extracted text stays in object storage."""

    def __init__(self, redis_client=None, key_prefix: str = "patent-agent:parse-only:v1"):
        if redis_client is None:
            from rag.utils.redis_conn import REDIS_CONN

            redis_client = REDIS_CONN.REDIS
        if redis_client is None:
            raise ParseOnlyContractError(ARTIFACT_STORE_UNAVAILABLE)
        self._redis = redis_client
        self._key_prefix = key_prefix
        self._expiry_key = f"{key_prefix}:expiry"

    def _record_key(self, artifact_id: str) -> str:
        return f"{self._key_prefix}:artifact:{artifact_id}"

    @contextmanager
    def lock(self, artifact_id: str):
        lock = self._redis.lock(f"{self._key_prefix}:lock:{artifact_id}", timeout=30, blocking_timeout=5)
        acquired = False
        try:
            acquired = bool(lock.acquire())
            if not acquired:
                raise ParseOnlyContractError(ARTIFACT_STORE_UNAVAILABLE)
            yield
        except ParseOnlyContractError:
            raise
        except Exception as exc:
            raise ParseOnlyContractError(ARTIFACT_STORE_UNAVAILABLE) from exc
        finally:
            if acquired:
                try:
                    lock.release()
                except Exception as exc:
                    raise ParseOnlyContractError(ARTIFACT_STORE_UNAVAILABLE) from exc

    def get(self, artifact_id: str) -> dict[str, Any] | None:
        try:
            raw = self._redis.get(self._record_key(artifact_id))
            if raw is None:
                return None
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError("parse-only metadata must be an object")
            return value
        except Exception as exc:
            raise ParseOnlyContractError(ARTIFACT_STORE_UNAVAILABLE) from exc

    def put_and_schedule(self, artifact_id: str, record: dict[str, Any], retention_seconds: int | None, due_at: datetime) -> None:
        try:
            pipeline = self._redis.pipeline(transaction=True)
            expiry = None if retention_seconds is None else max(1, int(retention_seconds))
            pipeline.set(self._record_key(artifact_id), canonical_json(record), ex=expiry)
            pipeline.zadd(self._expiry_key, {artifact_id: due_at.timestamp()})
            results = pipeline.execute()
            if not results or not results[0]:
                raise RuntimeError("metadata write failed")
        except Exception as exc:
            raise ParseOnlyContractError(ARTIFACT_STORE_UNAVAILABLE) from exc

    def delete_and_unschedule(self, artifact_id: str) -> None:
        try:
            pipeline = self._redis.pipeline(transaction=True)
            pipeline.delete(self._record_key(artifact_id))
            pipeline.zrem(self._expiry_key, artifact_id)
            pipeline.execute()
        except Exception as exc:
            raise ParseOnlyContractError(ARTIFACT_STORE_UNAVAILABLE) from exc

    def due(self, now: datetime, limit: int = 100) -> list[str]:
        try:
            values = self._redis.zrangebyscore(self._expiry_key, "-inf", now.timestamp(), start=0, num=limit)
            return [value.decode("utf-8") if isinstance(value, bytes) else value for value in values]
        except Exception as exc:
            raise ParseOnlyContractError(ARTIFACT_STORE_UNAVAILABLE) from exc

    def unschedule(self, artifact_id: str) -> None:
        try:
            self._redis.zrem(self._expiry_key, artifact_id)
        except Exception as exc:
            raise ParseOnlyContractError(ARTIFACT_STORE_UNAVAILABLE) from exc


def _default_metadata_store():
    return RedisParseOnlyMetadataStore()


class ParseOnlyService:
    """Stores short-lived extraction envelopes in object storage with Redis lifecycle state."""

    def __init__(
        self,
        physical_parser: Callable[[bytes], dict[str, Any]] | None = None,
        clock: Callable[[], datetime] | None = None,
        artifact_ttl: timedelta = timedelta(minutes=15),
        store_dir: Path | str | None = None,
        object_storage=None,
        metadata_store=None,
        object_bucket: str | None = None,
        cleanup_interval: float = 30.0,
        start_janitor: bool = False,
    ):
        self._physical_parser = physical_parser or self._parse_pdf_physical
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._artifact_ttl = artifact_ttl
        self._cleanup_interval = cleanup_interval
        self._janitor_stop = threading.Event()
        self._janitor_thread: threading.Thread | None = None
        self._store_dir_fd: int | None = None
        self._distributed_store = store_dir is None
        try:
            if self._distributed_store:
                self._object_storage = object_storage or _default_object_storage()
                self._metadata_store = metadata_store or _default_metadata_store()
                self._object_bucket = object_bucket or os.environ.get("PATENT_AGENT_PARSE_ONLY_BUCKET", "patent-agent-parse-only")
                self._store_dir = None
                if start_janitor:
                    self.start_janitor()
            else:
                self._object_storage = None
                self._metadata_store = None
                self._object_bucket = None
                self._store_dir = Path(store_dir)
                self._store_dir.mkdir(parents=True, exist_ok=True)
                if os.name == "posix":
                    self._store_dir_fd = self._open_private_directory()
                self._harden_directory()
        except ParseOnlyContractError:
            raise
        except Exception as exc:
            raise self._store_error(exc) from exc

    @staticmethod
    def _parse_pdf_physical(file_bytes: bytes) -> dict[str, Any]:
        from ragflow_parse_only.physical import extract_pdf_physical

        return extract_pdf_physical(file_bytes)

    def start_janitor(self) -> None:
        if not self._distributed_store or (self._janitor_thread and self._janitor_thread.is_alive()):
            return
        self._janitor_stop.clear()
        self._janitor_thread = threading.Thread(target=self._janitor_loop, name="parse-only-artifact-janitor", daemon=True)
        self._janitor_thread.start()

    def stop_janitor(self) -> None:
        self._janitor_stop.set()
        if self._janitor_thread and self._janitor_thread.is_alive():
            self._janitor_thread.join(timeout=max(1.0, self._cleanup_interval * 2))

    def _janitor_loop(self) -> None:
        while not self._janitor_stop.wait(self._cleanup_interval):
            try:
                self._sweep_expired()
            except ParseOnlyContractError:
                logging.exception("Parse-only artifact janitor could not reach shared storage")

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
        self._sweep_expired()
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
        artifact = {
            "lifecycle": "active",
            "object_key": f"parse-only/{math.ceil(expires_at.timestamp())}/{artifact_id}-{uuid.uuid4().hex}.json",
            "scope_sha256": scope_sha256,
            "envelope": _model_dump(envelope),
            "envelope_sha256": _sha256(canonical_json(envelope)),
            "expires_at": _isoformat(expires_at),
        }
        self._write_record(artifact_id, artifact)
        return self._summary(artifact_id, artifact)

    def get_artifact(self, artifact_id: str, parse_scope: dict[str, Any], scope_signature: str, tenant_id: str | None = None) -> dict[str, Any]:
        self._sweep_expired()
        _, scope_sha256 = self._validate_scope(parse_scope, scope_signature, tenant_id)
        artifact = self._get_authorized_artifact(artifact_id, scope_sha256)
        return artifact["envelope"]

    def delete_artifact(self, artifact_id: str, parse_scope: dict[str, Any], scope_signature: str, tenant_id: str | None = None) -> dict[str, str]:
        self._sweep_expired()
        _, scope_sha256 = self._validate_scope(parse_scope, scope_signature, tenant_id)
        artifact = self._read_record(artifact_id)
        if artifact is not None:
            try:
                if not hmac.compare_digest(artifact["scope_sha256"], scope_sha256):
                    raise ParseOnlyContractError("scope_mismatch")
                if artifact["lifecycle"] == "expired":
                    raise ParseOnlyContractError("artifact_expired")
                if artifact["lifecycle"] == "active":
                    self._write_tombstone(artifact_id, artifact["scope_sha256"], "deleted", self._parse_datetime(artifact["expires_at"]))
            except ParseOnlyContractError:
                raise
            except (KeyError, TypeError, ValueError) as exc:
                raise self._store_error(exc) from exc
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
        artifact = self._read_record(artifact_id)
        if artifact is None:
            raise ParseOnlyContractError("artifact_not_found")
        try:
            if not hmac.compare_digest(artifact["scope_sha256"], scope_sha256):
                raise ParseOnlyContractError("scope_mismatch")
            if artifact["lifecycle"] == "expired":
                raise ParseOnlyContractError("artifact_expired")
            if artifact["lifecycle"] != "active":
                raise ParseOnlyContractError("artifact_not_found")
            return artifact
        except ParseOnlyContractError:
            raise
        except (KeyError, TypeError, ValueError) as exc:
            raise self._store_error(exc) from exc

    def _sweep_expired(self) -> None:
        now = self._clock()
        if self._distributed_store:
            self._sweep_distributed_expired(now)
            return
        try:
            artifact_paths = self._store_paths(".json")
            temporary_paths = self._store_paths(".tmp")
            lease_paths = self._store_paths(".lease")
        except OSError as exc:
            raise self._store_error(exc) from exc
        try:
            for path in artifact_paths:
                artifact = self._read_record_path(path)
                if artifact is None:
                    continue
                if artifact["lifecycle"] == "active" and now >= self._parse_datetime(artifact["expires_at"]):
                    self._write_tombstone(path.stem, artifact["scope_sha256"], "expired", now + self._artifact_ttl)
                elif artifact["lifecycle"] != "active" and now >= self._parse_datetime(artifact["tombstone_expires_at"]):
                    self._unlink_path(path)
            self._sweep_stale_lease_files(lease_paths, now)
            self._sweep_stale_temporary_files(temporary_paths, now)
        except ParseOnlyContractError:
            raise
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise self._store_error(exc) from exc

    def _sweep_distributed_expired(self, now: datetime) -> None:
        metadata_error = None
        try:
            for artifact_id in self._metadata_store.due(now):
                artifact = self._metadata_store.get(artifact_id)
                if artifact is None:
                    self._metadata_store.unschedule(artifact_id)
                    continue
                if artifact["lifecycle"] == "active" and now >= self._parse_datetime(artifact["expires_at"]):
                    self._write_tombstone(artifact_id, artifact["scope_sha256"], "expired", now + self._artifact_ttl)
                elif artifact.get("cleanup_pending") and artifact.get("object_key"):
                    self._complete_tombstone_cleanup(artifact_id, artifact)
                elif artifact["lifecycle"] != "active" and now >= self._parse_datetime(artifact["tombstone_expires_at"]):
                    self._metadata_store.delete_and_unschedule(artifact_id)
        except ParseOnlyContractError as exc:
            metadata_error = exc
        except (KeyError, TypeError, ValueError) as exc:
            metadata_error = self._store_error(exc)

        object_error = None
        try:
            for object_key in self._object_storage.expired_keys(self._object_bucket, now):
                self._remove_object(object_key)
        except ParseOnlyContractError as exc:
            object_error = exc
        except Exception as exc:
            object_error = self._store_error(exc)
        if metadata_error is not None:
            raise metadata_error
        if object_error is not None:
            raise object_error

    def _write_tombstone(self, artifact_id: str, scope_sha256: str, lifecycle: str, expires_at: datetime) -> None:
        if self._distributed_store:
            with self._metadata_store.lock(artifact_id):
                existing = self._metadata_store.get(artifact_id)
                if existing is None:
                    return
                if not hmac.compare_digest(existing.get("scope_sha256", ""), scope_sha256):
                    raise ParseOnlyContractError("scope_mismatch")
                current_lifecycle = existing.get("lifecycle")
                if current_lifecycle != "active":
                    if lifecycle == "deleted" and current_lifecycle == "expired":
                        raise ParseOnlyContractError("artifact_expired")
                    if current_lifecycle != lifecycle:
                        return
                    pending = existing
                else:
                    object_key = existing.get("object_key")
                    pending = {
                        "lifecycle": lifecycle,
                        "scope_sha256": scope_sha256,
                        "tombstone_expires_at": _isoformat(expires_at),
                        "cleanup_pending": bool(object_key),
                        "object_key": object_key,
                    }
                    self._metadata_store.put_and_schedule(artifact_id, pending, None, self._clock())
                object_key = pending.get("object_key")
            if object_key:
                self._complete_tombstone_cleanup(artifact_id, pending)
            return
        self._write_record(
            artifact_id,
            {
                "lifecycle": lifecycle,
                "scope_sha256": scope_sha256,
                "tombstone_expires_at": _isoformat(expires_at),
            },
        )

    def _complete_tombstone_cleanup(self, artifact_id: str, artifact: dict[str, Any]) -> None:
        object_key = artifact.get("object_key")
        if object_key:
            self._remove_object(object_key)
        with self._metadata_store.lock(artifact_id):
            current = self._metadata_store.get(artifact_id)
            if current is None or not current.get("cleanup_pending") or current.get("object_key") != object_key:
                return
            final = dict(current)
            final["cleanup_pending"] = False
            final.pop("object_key", None)
            due_at = self._parse_datetime(final["tombstone_expires_at"])
            self._metadata_store.put_and_schedule(
                artifact_id,
                final,
                max(1, int(self._artifact_ttl.total_seconds() * 2)),
                due_at,
            )

    def _record_path(self, artifact_id: str) -> Path | None:
        if not artifact_id.startswith("pe-") or not all(char.isalnum() or char == "-" for char in artifact_id):
            return None
        return self._store_dir / f"{artifact_id}.json"

    def _read_record(self, artifact_id: str) -> dict[str, Any] | None:
        if self._distributed_store:
            artifact = self._metadata_store.get(artifact_id)
            if artifact is None or artifact.get("lifecycle") != "active":
                return artifact
            object_key = artifact.get("object_key")
            if not isinstance(object_key, str) or not object_key.startswith("parse-only/"):
                raise self._store_error(ValueError("invalid object key"))
            try:
                payload = self._object_storage.get(self._object_bucket, object_key)
                if payload is None:
                    raise OSError("object payload unavailable")
                if isinstance(payload, str):
                    payload = payload.encode("utf-8")
                if _sha256(payload) != artifact.get("object_sha256"):
                    raise ValueError("object hash mismatch")
                validated_envelope = PhysicalExtractionEnvelope.model_validate_json(payload)
                if _sha256(canonical_json(validated_envelope)) != artifact.get("envelope_sha256"):
                    raise ValueError("envelope hash mismatch")
                return {**artifact, "envelope": _model_dump(validated_envelope)}
            except ParseOnlyContractError:
                raise
            except Exception as exc:
                raise self._store_error(exc) from exc
        path = self._record_path(artifact_id)
        return self._read_record_path(path) if path else None

    def _read_record_path(self, path: Path) -> dict[str, Any] | None:
        try:
            if os.name == "posix":
                descriptor = self._open_store_file(path.name, os.O_RDONLY)
                with os.fdopen(descriptor, "r", encoding="utf-8") as record_file:
                    return json.load(record_file)
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (json.JSONDecodeError, OSError) as exc:
            raise self._store_error(exc) from exc

    def _write_record(self, artifact_id: str, artifact: dict[str, Any]) -> None:
        if self._distributed_store:
            self._write_distributed_record(artifact_id, artifact)
            return
        path = self._record_path(artifact_id)
        if path is None:
            raise ParseOnlyContractError("artifact_not_found")
        temporary_path = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
        lease_path = self._lease_path(temporary_path)
        replaced = False
        committed = False
        lease_descriptor = None
        try:
            lease_descriptor = self._acquire_writer_lease(lease_path)
            self._write_temporary_record(temporary_path, canonical_json(artifact))
            self._replace_record(temporary_path, path)
            replaced = True
            self._harden_file(path)
            committed = True
        except ParseOnlyContractError:
            if replaced:
                self._unlink_path(path)
            raise
        except OSError as exc:
            if replaced:
                self._unlink_path(path)
            raise self._store_error(exc) from exc
        finally:
            try:
                if not replaced:
                    self._unlink_path(temporary_path)
            finally:
                if lease_descriptor is not None:
                    self._discard_writer_lease(lease_descriptor, lease_path, committed=committed)

    def _write_distributed_record(self, artifact_id: str, artifact: dict[str, Any]) -> None:
        try:
            record = dict(artifact)
            envelope = record.pop("envelope", None)
            object_key = record.get("object_key")
            object_written = False
            if envelope is not None:
                if not isinstance(object_key, str) or not object_key.startswith("parse-only/"):
                    raise ValueError("invalid object key")
                payload = canonical_json(envelope)
                self._object_storage.put(self._object_bucket, object_key, payload)
                if not self._object_storage.obj_exist(self._object_bucket, object_key):
                    raise OSError("object write failed")
                object_written = True
                record["object_sha256"] = _sha256(payload)
            due_at = self._parse_datetime(record.get("expires_at") or record["tombstone_expires_at"])
            try:
                self._metadata_store.put_and_schedule(artifact_id, record, None, due_at)
            except Exception:
                if object_written:
                    try:
                        self._remove_object(object_key)
                    except ParseOnlyContractError:
                        logging.exception("Failed to roll back orphaned parse-only object; expiry-key janitor will retry")
                raise
        except ParseOnlyContractError:
            raise
        except Exception as exc:
            raise self._store_error(exc) from exc

    def _remove_object(self, object_key: str) -> None:
        try:
            self._object_storage.rm(self._object_bucket, object_key)
            if self._object_storage.obj_exist(self._object_bucket, object_key):
                raise OSError("object deletion failed")
        except Exception as exc:
            raise self._store_error(exc) from exc

    def _write_temporary_record(self, temporary_path: Path, payload: bytes) -> None:
        descriptor = None
        try:
            descriptor = self._open_store_file(temporary_path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as temporary_file:
                descriptor = None
                temporary_file.write(payload)
                temporary_file.flush()
                os.fsync(temporary_file.fileno())
            self._harden_file(temporary_path)
        finally:
            if descriptor is not None:
                os.close(descriptor)

    def _sweep_stale_temporary_files(self, temporary_paths: list[Path], now: datetime) -> None:
        for path in temporary_paths:
            try:
                modified_at = datetime.fromtimestamp(self._store_stat(path).st_mtime, timezone.utc)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise self._store_error(exc) from exc
            if now < modified_at + self._artifact_ttl:
                continue
            try:
                self._store_stat(self._lease_path(path))
                continue
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise self._store_error(exc) from exc
            self._unlink_path(path)

    def _sweep_stale_lease_files(self, lease_paths: list[Path], now: datetime) -> None:
        for lease_path in lease_paths:
            descriptor = None
            locked = False
            remove_after_close = False
            try:
                descriptor = self._open_store_file(lease_path.name, os.O_RDWR)
                locked = self._try_lock_writer_lease(descriptor)
                if not locked:
                    continue
                opened_metadata = os.fstat(descriptor)
                try:
                    path_metadata = self._store_stat(lease_path)
                except FileNotFoundError:
                    continue
                if (opened_metadata.st_dev, opened_metadata.st_ino) != (path_metadata.st_dev, path_metadata.st_ino):
                    continue
                lease_modified_at = datetime.fromtimestamp(opened_metadata.st_mtime, timezone.utc)
                if now < lease_modified_at + self._artifact_ttl:
                    continue
                temporary_path = self._temporary_path_for_lease(lease_path)
                try:
                    temporary_modified_at = datetime.fromtimestamp(self._store_stat(temporary_path).st_mtime, timezone.utc)
                except FileNotFoundError:
                    remove_after_close = True
                else:
                    if now < temporary_modified_at + self._artifact_ttl:
                        continue
                    self._unlink_path(temporary_path)
                    remove_after_close = True
                if remove_after_close and os.name == "posix":
                    self._unlink_path(lease_path)
                    remove_after_close = False
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise self._store_error(exc) from exc
            finally:
                if descriptor is not None:
                    try:
                        if locked:
                            self._unlock_writer_lease(descriptor)
                    finally:
                        os.close(descriptor)
            if remove_after_close:
                self._unlink_path(lease_path)

    def _acquire_writer_lease(self, lease_path: Path) -> int:
        descriptor = None
        locked = False
        acquired = False
        created = False
        try:
            descriptor = self._open_store_file(lease_path.name, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
            created = True
            if os.write(descriptor, b"\0") != 1:
                raise OSError("writer lease sentinel could not be written")
            self._lock_writer_lease(descriptor)
            locked = True
            os.fsync(descriptor)
            self._harden_file(lease_path)
            opened_metadata = os.fstat(descriptor)
            path_metadata = self._store_stat(lease_path)
            if (opened_metadata.st_dev, opened_metadata.st_ino) != (path_metadata.st_dev, path_metadata.st_ino):
                raise OSError("writer lease changed during acquisition")
            acquired = True
            return descriptor
        except ParseOnlyContractError:
            raise
        except OSError as exc:
            raise self._store_error(exc) from exc
        finally:
            if descriptor is not None and not acquired:
                try:
                    try:
                        if locked:
                            self._unlock_writer_lease(descriptor)
                    finally:
                        os.close(descriptor)
                finally:
                    if created:
                        self._unlink_path(lease_path)

    def _discard_writer_lease(self, descriptor: int, lease_path: Path, *, committed: bool) -> None:
        if os.name == "posix":
            try:
                self._unlink_path(lease_path)
            finally:
                self._release_writer_lease(descriptor)
            return
        release_error = None
        try:
            self._release_writer_lease(descriptor)
        except ParseOnlyContractError as exc:
            release_error = exc
        try:
            self._unlink_path(lease_path)
        except ParseOnlyContractError as exc:
            cause = exc.__cause__
            sharing_violation = isinstance(cause, PermissionError) and getattr(cause, "winerror", None) in (32, 33)
            if not (committed and sharing_violation):
                raise
        if release_error is not None:
            raise release_error

    def _release_writer_lease(self, descriptor: int) -> None:
        try:
            self._unlock_writer_lease(descriptor)
        except OSError as exc:
            raise self._store_error(exc) from exc
        finally:
            os.close(descriptor)

    @staticmethod
    def _lock_writer_lease(descriptor: int) -> None:
        os.lseek(descriptor, 0, os.SEEK_SET)
        if os.name == "posix":
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_EX)
            return
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(descriptor, msvcrt.LK_LOCK, 1)
            return
        raise OSError("unsupported writer lease platform")

    @staticmethod
    def _try_lock_writer_lease(descriptor: int) -> bool:
        os.lseek(descriptor, 0, os.SEEK_SET)
        if os.name == "posix":
            import fcntl

            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True
        if os.name == "nt":
            import msvcrt

            try:
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            except PermissionError:
                return False
            return True
        raise OSError("unsupported writer lease platform")

    @staticmethod
    def _unlock_writer_lease(descriptor: int) -> None:
        os.lseek(descriptor, 0, os.SEEK_SET)
        if os.name == "posix":
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_UN)
            return
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
            return
        raise OSError("unsupported writer lease platform")

    @staticmethod
    def _lease_path(temporary_path: Path) -> Path:
        return Path(f"{temporary_path}.lease")

    @staticmethod
    def _temporary_path_for_lease(lease_path: Path) -> Path:
        suffix = ".lease"
        if not lease_path.name.endswith(suffix):
            raise ParseOnlyContractError(ARTIFACT_STORE_UNAVAILABLE)
        return lease_path.with_name(lease_path.name[:-len(suffix)])

    def _harden_directory(self) -> None:
        if os.name != "posix":
            return
        self._validate_store_directory(require_private=False)
        try:
            os.fchmod(self._store_dir_fd, 0o700)
            self._verify_private_metadata(os.fstat(self._store_dir_fd), 0o700)
        except OSError as exc:
            raise ParseOnlyContractError(ARTIFACT_STORE_UNAVAILABLE) from exc

    def _harden_file(self, path: Path) -> None:
        if os.name != "posix":
            return
        descriptor = None
        try:
            descriptor = self._open_store_file(path.name, os.O_RDONLY)
            os.fchmod(descriptor, 0o600)
            self._verify_private_metadata(os.fstat(descriptor), 0o600)
        except OSError as exc:
            raise ParseOnlyContractError(ARTIFACT_STORE_UNAVAILABLE) from exc
        finally:
            if descriptor is not None:
                os.close(descriptor)

    def _open_private_directory(self) -> int:
        try:
            metadata = os.lstat(self._store_dir)
            self._verify_store_directory(metadata)
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            descriptor = os.open(self._store_dir, flags)
            try:
                opened_metadata = os.fstat(descriptor)
                self._verify_store_directory(opened_metadata)
                if (metadata.st_dev, metadata.st_ino) != (opened_metadata.st_dev, opened_metadata.st_ino):
                    raise OSError("private artifact storage changed during initialization")
                return descriptor
            except Exception:
                os.close(descriptor)
                raise
        except OSError as exc:
            raise ParseOnlyContractError(ARTIFACT_STORE_UNAVAILABLE) from exc

    def _validate_store_directory(self, require_private: bool = True) -> None:
        if os.name != "posix":
            return
        try:
            path_metadata = os.lstat(self._store_dir)
            self._verify_store_directory(path_metadata)
            descriptor_metadata = os.fstat(self._store_dir_fd)
            self._verify_store_directory(descriptor_metadata)
            if (path_metadata.st_dev, path_metadata.st_ino) != (descriptor_metadata.st_dev, descriptor_metadata.st_ino):
                raise OSError("private artifact storage path changed")
            if require_private:
                self._verify_private_metadata(descriptor_metadata, 0o700)
        except OSError as exc:
            raise ParseOnlyContractError(ARTIFACT_STORE_UNAVAILABLE) from exc

    @staticmethod
    def _verify_store_directory(metadata: os.stat_result) -> None:
        if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode) or (hasattr(os, "getuid") and metadata.st_uid != os.getuid()):
            raise OSError("private artifact storage directory is unavailable")

    @staticmethod
    def _verify_private_metadata(metadata: os.stat_result, mode: int) -> None:
        if stat.S_IMODE(metadata.st_mode) != mode or (hasattr(os, "getuid") and metadata.st_uid != os.getuid()):
            raise OSError("private artifact storage permissions are unavailable")

    def _store_paths(self, suffix: str) -> list[Path]:
        self._validate_store_directory()
        if os.name == "posix":
            try:
                return [self._store_dir / name for name in os.listdir(self._store_dir_fd) if name.startswith("pe-") and name.endswith(suffix)]
            except OSError as exc:
                raise self._store_error(exc) from exc
        return list(self._store_dir.glob(f"pe-*{suffix}"))

    def _store_stat(self, path: Path) -> os.stat_result:
        self._validate_store_directory()
        if os.name == "posix":
            return os.stat(path.name, dir_fd=self._store_dir_fd, follow_symlinks=False)
        return path.stat()

    def _open_store_file(self, name: str, flags: int, mode: int = 0o600) -> int:
        self._validate_store_directory()
        if os.name == "posix":
            return os.open(name, flags | os.O_NOFOLLOW, mode, dir_fd=self._store_dir_fd)
        return os.open(self._store_dir / name, flags, mode)

    def _replace_record(self, temporary_path: Path, path: Path) -> None:
        self._validate_store_directory()
        if os.name == "posix":
            os.replace(temporary_path.name, path.name, src_dir_fd=self._store_dir_fd, dst_dir_fd=self._store_dir_fd)
            return
        os.replace(temporary_path, path)

    def _unlink_path(self, path: Path) -> None:
        try:
            self._validate_store_directory()
            if os.name == "posix":
                os.unlink(path.name, dir_fd=self._store_dir_fd)
                return
            path.unlink(missing_ok=True)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise self._store_error(exc) from exc

    @staticmethod
    def _store_error(_exc: Exception) -> ParseOnlyContractError:
        return ParseOnlyContractError(ARTIFACT_STORE_UNAVAILABLE)

    @staticmethod
    def _parse_datetime(value: str) -> datetime:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    @staticmethod
    def _summary(artifact_id: str, artifact: dict[str, Any]) -> dict[str, Any]:
        envelope = artifact["envelope"]
        return {
            "status": "succeeded",
            "artifact_id": artifact_id,
            "content_sha256": envelope["content_sha256"],
            "envelope_sha256": artifact["envelope_sha256"],
            "scope_sha256": envelope["scope_sha256"],
            "source_sha256": envelope["content"]["source_sha256"],
            "schema_version": SCHEMA_VERSION,
            "physical_extraction_profile": PHYSICAL_EXTRACTION_PROFILE,
            "upstream_commit": UPSTREAM_COMMIT,
            "fork_patch_version": FORK_PATCH_VERSION,
            "expires_at": artifact["expires_at"],
        }
