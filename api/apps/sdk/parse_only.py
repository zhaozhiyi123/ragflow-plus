import atexit
import json
import threading

from flask import Blueprint, jsonify, request

from api.utils.api_utils import token_required
from management.server.services.knowledgebases.parse_only_service import ParseOnlyContractError, ParseOnlyService


try:
    manager
except NameError:
    manager = Blueprint("parse_only", __name__)


parse_only_service = None
_parse_only_service_lock = threading.Lock()

_ERRORS = {
    "artifact_store_unavailable": (503, "Artifact storage is temporarily unavailable."),
    "artifact_expired": (404, "Artifact is unavailable."),
    "artifact_not_found": (404, "Artifact is unavailable."),
    "invalid_content_sha256": (400, "Invalid content hash."),
    "invalid_file": (400, "A PDF file is required."),
    "invalid_parse_scope": (400, "Invalid parse scope."),
    "invalid_physical_extraction_profile": (400, "Invalid physical extraction profile."),
    "invalid_scope_signature": (403, "Parse scope authorization failed."),
    "invalid_source_sha256": (400, "Source hash verification failed."),
    "parse_scope_secret_unavailable": (503, "Parse scope authorization is unavailable."),
    "physical_extraction_failed": (422, "Physical extraction failed."),
    "scope_mismatch": (403, "Parse scope authorization failed."),
}


def _error(error: ParseOnlyContractError):
    status, message = _ERRORS.get(error.code, (400, "Invalid parse-only request."))
    return jsonify({"code": error.code, "message": message}), status


def _service() -> ParseOnlyService:
    global parse_only_service
    if parse_only_service is None:
        with _parse_only_service_lock:
            if parse_only_service is None:
                service = ParseOnlyService(start_janitor=True)
                atexit.register(service.stop_janitor)
                parse_only_service = service
    return parse_only_service


def _scope_from_header():
    raw_scope = request.headers.get("X-Parse-Scope")
    if not raw_scope:
        raise ParseOnlyContractError("invalid_parse_scope")
    try:
        return json.loads(raw_scope)
    except json.JSONDecodeError as exc:
        raise ParseOnlyContractError("invalid_parse_scope") from exc


@manager.route("/parse-only", methods=["POST"])
@token_required
def create_parse_only_artifact(tenant_id):
    try:
        file_obj = request.files.get("file")
        if file_obj is None or not file_obj.filename:
            raise ParseOnlyContractError("invalid_file")
        try:
            parse_scope = json.loads(request.form.get("parse_scope", ""))
        except json.JSONDecodeError as exc:
            raise ParseOnlyContractError("invalid_parse_scope") from exc
        result = _service().create_artifact(
            filename=file_obj.filename,
            file_bytes=file_obj.read(),
            source_sha256=request.form.get("source_sha256", ""),
            physical_extraction_profile=request.form.get("physical_extraction_profile", ""),
            parse_scope=parse_scope,
            scope_signature=request.headers.get("X-Parse-Scope-Signature", ""),
            expected_content_sha256=request.form.get("content_sha256"),
            tenant_id=tenant_id,
        )
        return jsonify(result), 201
    except ParseOnlyContractError as error:
        return _error(error)


@manager.route("/parse-only/artifacts/<artifact_id>", methods=["GET"])
@token_required
def download_parse_only_artifact(artifact_id, tenant_id):
    try:
        return jsonify(_service().get_artifact(artifact_id, _scope_from_header(), request.headers.get("X-Parse-Scope-Signature", ""), tenant_id=tenant_id))
    except ParseOnlyContractError as error:
        return _error(error)


@manager.route("/parse-only/artifacts/<artifact_id>", methods=["DELETE"])
@token_required
def delete_parse_only_artifact(artifact_id, tenant_id):
    try:
        return jsonify(_service().delete_artifact(artifact_id, _scope_from_header(), request.headers.get("X-Parse-Scope-Signature", ""), tenant_id=tenant_id))
    except ParseOnlyContractError as error:
        return _error(error)
