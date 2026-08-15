import hashlib
import importlib.util
import io
import json
import sys
import threading
import types
from functools import wraps
from pathlib import Path

import pytest
from flask import Blueprint, Flask, jsonify, request

from management.server.services.knowledgebases.parse_only_service import ParseOnlyContractError, ParseOnlyService, canonical_json, sign_scope
from management.server.services.knowledgebases import parse_only_service as parse_only_service_module


PDF_BYTES = b"%PDF-1.7\nreference patent D1\n%%EOF"
SOURCE_SHA256 = hashlib.sha256(PDF_BYTES).hexdigest()
SECRET = "parse-only-http-test-secret"


def scope(**overrides):
    value = {
        "scope_version": "patent-parse-scope-v1",
        "tenant_id": "tenant-demo",
        "case_id": "case-demo",
        "owner_id": "owner-demo",
        "case_corpus_version_id": "ccv-demo-v1",
        "case_analysis_version_id": "cav-demo-v1",
        "reference_patent_id": "rp-demo-d1",
        "source_sha256": SOURCE_SHA256,
    }
    value.update(overrides)
    return value


def physical_parser(_: bytes):
    return {"pages": [{"page_index": 0}], "blocks": [{"block_id": "block-0001", "page_index": 0, "block_type": "text", "text": "Patent reference D1", "bbox": [10, 20, 30, 40], "reading_order": 0}]}


@pytest.fixture(autouse=True)
def clear_datasets():
    yield


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("PATENT_AGENT_PARSE_SCOPE_SECRET", SECRET)
    api_module = types.ModuleType("api")
    api_module.__path__ = []
    utils_module = types.ModuleType("api.utils")
    api_utils_module = types.ModuleType("api.utils.api_utils")

    def token_required(func):
        @wraps(func)
        def wrapped(*args, **kwargs):
            if request.headers.get("Authorization") != "Bearer test-token":
                return jsonify({"code": "authentication_required", "message": "Authentication required."}), 401
            return func(*args, tenant_id="tenant-demo", **kwargs)
        return wrapped

    api_utils_module.token_required = token_required
    monkeypatch.setitem(sys.modules, "api", api_module)
    monkeypatch.setitem(sys.modules, "api.utils", utils_module)
    monkeypatch.setitem(sys.modules, "api.utils.api_utils", api_utils_module)
    route_path = Path(__file__).resolve().parents[5] / "api" / "apps" / "sdk" / "parse_only.py"
    spec = importlib.util.spec_from_file_location("parse_only_http_test_route", route_path)
    route_module = importlib.util.module_from_spec(spec)
    route_module.manager = Blueprint("parse_only_http_test", __name__)
    sys.modules[spec.name] = route_module
    spec.loader.exec_module(route_module)
    route_module.parse_only_service = ParseOnlyService(physical_parser=physical_parser, store_dir=tmp_path / "http-store")
    app = Flask(__name__)
    app.register_blueprint(route_module.manager, url_prefix="/api/v1")
    test_client = app.test_client()
    test_client.parse_only_route = route_module
    return test_client


def auth_headers(request_scope):
    return {"Authorization": "Bearer test-token", "X-Parse-Scope-Signature": sign_scope(canonical_json(request_scope))}


def post_artifact(client, request_scope=None):
    request_scope = request_scope or scope()
    data = {
        "file": (io.BytesIO(PDF_BYTES), "reference-D1.pdf"),
        "source_sha256": SOURCE_SHA256,
        "physical_extraction_profile": "mineru_pdf_v1",
        "parse_scope": json.dumps(request_scope, separators=(",", ":")),
    }
    return client.post("/api/v1/parse-only", data=data, headers=auth_headers(request_scope))


def test_parse_only_http_contract_is_scope_bound_and_does_not_index(client):
    created = post_artifact(client)
    assert created.status_code == 201
    summary = created.get_json()
    assert summary["status"] == "succeeded"
    assert summary["schema_version"] == "patent-physical-extraction-v1"
    assert summary["upstream_commit"] == "0c84e64c8dd8fe1d17988c1151e4dd817a96e60e"
    assert summary["fork_patch_version"] == "patent-agent-parse-only-v1"

    correct_scope = scope()
    download_headers = auth_headers(correct_scope)
    download_headers["X-Parse-Scope"] = canonical_json(correct_scope).decode("utf-8")
    downloaded = client.get(f"/api/v1/parse-only/artifacts/{summary['artifact_id']}", headers=download_headers)
    assert downloaded.status_code == 200
    assert downloaded.get_json()["content"]["blocks"][0]["block_id"] == "block-0001"

    other_case = scope(case_id="case-other")
    denied_headers = auth_headers(other_case)
    denied_headers["X-Parse-Scope"] = canonical_json(other_case).decode("utf-8")
    assert client.get(f"/api/v1/parse-only/artifacts/{summary['artifact_id']}", headers=denied_headers).status_code == 403
    assert client.delete(f"/api/v1/parse-only/artifacts/{summary['artifact_id']}", headers=denied_headers).status_code == 403

    deleted = client.delete(f"/api/v1/parse-only/artifacts/{summary['artifact_id']}", headers=download_headers)
    assert deleted.status_code == 200
    assert deleted.get_json()["status"] == "deleted"
    assert client.delete(f"/api/v1/parse-only/artifacts/{summary['artifact_id']}", headers=download_headers).status_code == 200


def test_artifact_store_failure_has_a_safe_stable_http_contract(client):
    class UnavailableStore:
        def create_artifact(self, **_kwargs):
            raise ParseOnlyContractError("artifact_store_unavailable")

    client.parse_only_route.parse_only_service = UnavailableStore()

    response = post_artifact(client)

    assert response.status_code == 503
    assert response.get_json() == {"code": "artifact_store_unavailable", "message": "Artifact storage is temporarily unavailable."}


def test_route_init_failure_is_deferred_to_a_safe_http_contract(monkeypatch):
    monkeypatch.setenv("PATENT_AGENT_PARSE_SCOPE_SECRET", SECRET)
    api_module = types.ModuleType("api")
    api_module.__path__ = []
    utils_module = types.ModuleType("api.utils")
    api_utils_module = types.ModuleType("api.utils.api_utils")

    def token_required(func):
        @wraps(func)
        def wrapped(*args, **kwargs):
            return func(*args, tenant_id="tenant-demo", **kwargs)
        return wrapped

    class FailingStoreService:
        def __init__(self, **_kwargs):
            raise ParseOnlyContractError("artifact_store_unavailable")

    api_utils_module.token_required = token_required
    monkeypatch.setitem(sys.modules, "api", api_module)
    monkeypatch.setitem(sys.modules, "api.utils", utils_module)
    monkeypatch.setitem(sys.modules, "api.utils.api_utils", api_utils_module)
    monkeypatch.setattr(parse_only_service_module, "ParseOnlyService", FailingStoreService)
    route_path = Path(__file__).resolve().parents[5] / "api" / "apps" / "sdk" / "parse_only.py"
    spec = importlib.util.spec_from_file_location("parse_only_http_init_failure_route", route_path)
    route_module = importlib.util.module_from_spec(spec)
    route_module.manager = Blueprint("parse_only_http_init_failure", __name__)
    monkeypatch.setitem(sys.modules, spec.name, route_module)
    spec.loader.exec_module(route_module)
    app = Flask(__name__)
    app.register_blueprint(route_module.manager, url_prefix="/api/v1")

    response = post_artifact(app.test_client())

    assert response.status_code == 503
    assert response.get_json() == {"code": "artifact_store_unavailable", "message": "Artifact storage is temporarily unavailable."}


def test_lazy_service_initialization_is_singleton_under_concurrent_first_requests(client, monkeypatch):
    route = client.parse_only_route
    created = []
    registered = []

    class Service:
        def __init__(self, **_kwargs):
            created.append(self)

        def stop_janitor(self):
            pass

    route.parse_only_service = None
    monkeypatch.setattr(route, "ParseOnlyService", Service)
    monkeypatch.setattr(route.atexit, "register", lambda callback: registered.append(callback))
    results = []
    threads = [threading.Thread(target=lambda: results.append(route._service())) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(created) == 1
    assert results == [created[0]] * 8
    assert registered == [created[0].stop_janitor]
