import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import types
import zipfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import wraps
from io import BytesIO
from pathlib import Path

import pytest

MANAGEMENT_SERVER_ROOT = Path(__file__).resolve().parents[1]
if str(MANAGEMENT_SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(MANAGEMENT_SERVER_ROOT))

from ragflow_parse_only.service import (
    ParseOnlyContractError,
    ParseOnlyService,
    PhysicalBlock,
    PhysicalExtractionContent,
    PhysicalExtractionEnvelope,
    ParseRequestScope,
    RedisParseOnlyMetadataStore,
    StrictMinioParseOnlyObjectStorage,
    canonical_json,
    sign_scope,
)
from ragflow_parse_only.physical import extract_pdf_physical
from ragflow_parse_only import service as parse_only_service_module


PDF_BYTES = b"%PDF-1.7\nreference patent D1\n%%EOF"
SOURCE_SHA256 = hashlib.sha256(PDF_BYTES).hexdigest()
SECRET = "parse-only-test-secret"

MANAGEMENT_DOCUMENT_PARSER_IMPORT_SCRIPT = textwrap.dedent(
    """
    import sys
    import types

    database = types.ModuleType("database")
    database.MINIO_CONFIG = {}
    database.get_es_client = lambda: None
    database.get_minio_client = lambda: None
    sys.modules["database"] = database

    tokenizer = types.ModuleType("services.knowledgebases.rag_tokenizer")
    tokenizer.RagTokenizer = type("RagTokenizer", (), {"tokenize": lambda *_: ""})
    sys.modules["services.knowledgebases.rag_tokenizer"] = tokenizer

    excel_parser = types.ModuleType("services.knowledgebases.excel_parser")
    excel_parser.parse_excel_file = lambda _path: []
    sys.modules["services.knowledgebases.excel_parser"] = excel_parser

    utils = types.ModuleType("services.knowledgebases.utils")
    utils._create_task_record = lambda *_: None
    utils._update_document_progress = lambda *_args, **_kwargs: None
    utils._update_kb_chunk_count = lambda *_: None
    utils.generate_uuid = lambda: "management-import-test"
    utils.get_bbox_from_block = lambda block: block.get("bbox", [0, 0, 0, 0])
    sys.modules["services.knowledgebases.utils"] = utils

    magic_pdf = types.ModuleType("magic_pdf")
    magic_pdf_config = types.ModuleType("magic_pdf.config")
    magic_pdf_enums = types.ModuleType("magic_pdf.config.enums")
    magic_pdf_enums.SupportedPdfParseMethod = types.SimpleNamespace(OCR="ocr")
    magic_pdf_data = types.ModuleType("magic_pdf.data")
    magic_pdf_reader_writer = types.ModuleType("magic_pdf.data.data_reader_writer")
    magic_pdf_reader_writer.FileBasedDataReader = object
    magic_pdf_reader_writer.FileBasedDataWriter = object
    magic_pdf_dataset = types.ModuleType("magic_pdf.data.dataset")
    magic_pdf_dataset.PymuDocDataset = object
    magic_pdf_read_api = types.ModuleType("magic_pdf.data.read_api")
    magic_pdf_read_api.read_local_images = lambda *_: None
    magic_pdf_read_api.read_local_office = lambda *_: None
    magic_pdf_model = types.ModuleType("magic_pdf.model")
    magic_pdf_analyze = types.ModuleType("magic_pdf.model.doc_analyze_by_custom_model")
    magic_pdf_analyze.doc_analyze = lambda *_args, **_kwargs: None
    sys.modules.update({
        "magic_pdf": magic_pdf,
        "magic_pdf.config": magic_pdf_config,
        "magic_pdf.config.enums": magic_pdf_enums,
        "magic_pdf.data": magic_pdf_data,
        "magic_pdf.data.data_reader_writer": magic_pdf_reader_writer,
        "magic_pdf.data.dataset": magic_pdf_dataset,
        "magic_pdf.data.read_api": magic_pdf_read_api,
        "magic_pdf.model": magic_pdf_model,
        "magic_pdf.model.doc_analyze_by_custom_model": magic_pdf_analyze,
    })

    from services.knowledgebases import document_parser

    assert document_parser.perform_parse
    assert "api" not in sys.modules
    """
)


def test_management_source_startup_imports_document_parser_without_api_package():
    repository_root = Path(__file__).resolve().parents[3]
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            MANAGEMENT_DOCUMENT_PARSER_IMPORT_SCRIPT,
        ],
        cwd=repository_root / "management" / "server",
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr


def test_management_docker_layout_imports_document_parser_without_api_package(tmp_path):
    repository_root = Path(__file__).resolve().parents[3]
    docker_app_dir = tmp_path / "app"
    shutil.copytree(repository_root / "management" / "server", docker_app_dir)
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            MANAGEMENT_DOCUMENT_PARSER_IMPORT_SCRIPT,
        ],
        cwd=docker_app_dir,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr


def _standard_build_python_or_skip():
    candidates = (sys.executable, getattr(sys, "_base_executable", ""), shutil.which("python"))
    for candidate in dict.fromkeys(candidate for candidate in candidates if candidate):
        probe = subprocess.run(
            [candidate, "-c", "import sys, setuptools.build_meta; print(int(sys.version_info >= (3, 13)))"],
            capture_output=True,
            text=True,
            check=False,
        )
        if probe.returncode == 0:
            return candidate, probe.stdout.strip() == "1"
    pytest.skip("No Python interpreter with setuptools.build_meta is available for wheel smoke testing")


def _copy_distribution_source(repository_root, build_source):
    for filename in ("pyproject.toml", "README.md", "LICENSE"):
        shutil.copy2(repository_root / filename, build_source / filename)
    for relative_path in (
        "agent",
        "agentic_reasoning",
        "api",
        "flask_session",
        "graphrag",
        "intergrations",
        "rag",
        "sdk",
        "management/server/ragflow_parse_only",
    ):
        source = repository_root / relative_path
        if source.is_dir():
            shutil.copytree(source, build_source / relative_path)


def test_wheel_install_exposes_parse_only_service_and_route_without_management(tmp_path):
    repository_root = Path(__file__).resolve().parents[3]
    wheel_dir = tmp_path / "wheel"
    venv_dir = tmp_path / "venv"
    build_source = tmp_path / "source"
    pyproject = (repository_root / "pyproject.toml").read_text(encoding="utf-8")
    assert pyproject.startswith('[build-system]\nrequires = ["setuptools>=72"]\nbuild-backend = "setuptools.build_meta"\n')
    build_python, ignore_requires_python = _standard_build_python_or_skip()
    build_source.mkdir()
    _copy_distribution_source(repository_root, build_source)
    source_build_artifacts = {
        path: path.exists()
        for path in (repository_root / "build", repository_root / "ragflow.egg-info")
    }
    wheel_command = [
        build_python,
        "-m",
        "pip",
        "wheel",
        "--no-deps",
        "--no-index",
        "--no-build-isolation",
        "--wheel-dir",
        str(wheel_dir),
    ]
    if ignore_requires_python:
        wheel_command.append("--ignore-requires-python")
    wheel_command.append(str(build_source))
    subprocess.run(
        wheel_command,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    subprocess.run(
        [build_python, "-m", "venv", "--system-site-packages", str(venv_dir)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    venv_python = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    wheel = next(wheel_dir.glob("ragflow-*.whl"))
    with zipfile.ZipFile(wheel) as archive:
        metadata = archive.read("ragflow-0.18.0.dist-info/METADATA").decode("utf-8")
    assert "Provides-Extra: full" in metadata
    assert re.search(r"Requires-Dist: bcembedding.*extra == ['\"]full['\"]", metadata)
    assert "Description-Content-Type: text/markdown" in metadata
    assert "GNU AFFERO GENERAL PUBLIC LICENSE" in metadata
    assert "Star History" in metadata
    install_command = [str(venv_python), "-m", "pip", "install", "--no-index", "--no-deps"]
    if ignore_requires_python:
        install_command.append("--ignore-requires-python")
    install_command.append(str(wheel))
    subprocess.run(
        install_command,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )

    script = textwrap.dedent(
        """
        import importlib.util
        import sys
        import types
        from pathlib import Path

        flask = types.ModuleType("flask")
        class Blueprint:
            def __init__(self, *_args, **_kwargs):
                pass
            def route(self, *_args, **_kwargs):
                return lambda function: function
        flask.Blueprint = Blueprint
        flask.jsonify = lambda value: value
        flask.request = types.SimpleNamespace(headers={}, files={}, form={})
        sys.modules["flask"] = flask

        from ragflow_parse_only.service import ParseOnlyService

        beartype = types.ModuleType("beartype")
        beartype_claw = types.ModuleType("beartype.claw")
        beartype_claw.beartype_this_package = lambda: None
        sys.modules["beartype"] = beartype
        sys.modules["beartype.claw"] = beartype_claw
        dotenv = types.ModuleType("dotenv")
        dotenv.load_dotenv = lambda *_args, **_kwargs: None
        sys.modules["dotenv"] = dotenv
        import api
        assert "site-packages" in api.__file__

        api_utils = types.ModuleType("api.utils.api_utils")
        api_utils.token_required = lambda function: function
        sys.modules["api.utils.api_utils"] = api_utils

        route_path = next(
            Path(path) / "api" / "apps" / "sdk" / "parse_only.py"
            for path in sys.path
            if (Path(path) / "api" / "apps" / "sdk" / "parse_only.py").is_file()
        )
        assert "site-packages" in str(route_path)

        page_loader_path = route_path.parents[1] / "page_loader.py"
        page_loader_spec = importlib.util.spec_from_file_location("installed_page_loader", page_loader_path)
        page_loader = importlib.util.module_from_spec(page_loader_spec)
        page_loader_spec.loader.exec_module(page_loader)
        assert route_path in page_loader.search_pages_path(route_path.parents[1])

        spec = importlib.util.spec_from_file_location("installed_parse_only_route", route_path)
        route = importlib.util.module_from_spec(spec)
        route.manager = Blueprint("installed_parse_only_route", __name__)
        sys.modules[spec.name] = route
        spec.loader.exec_module(route)

        assert route.create_parse_only_artifact
        assert route.download_parse_only_artifact
        assert route.delete_parse_only_artifact
        assert not any(name == "management" or name.startswith("management.") for name in sys.modules)
        """
    )
    completed = subprocess.run(
        [str(venv_python), "-c", script],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert source_build_artifacts == {
        path: path.exists()
        for path in source_build_artifacts
    }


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
    return {
        "pages": [{"page_index": 0}],
        "blocks": [{"block_id": "block-0001", "page_index": 0, "block_type": "text", "text": "Patent reference D1", "bbox": [10, 20, 30, 40], "reading_order": 0}],
    }


class FakeObjectStorage:
    def __init__(self):
        self.objects = {}
        self.puts = []
        self.removals = []
        self.fail_remove = False
        self._lock = threading.Lock()

    def put(self, bucket, object_key, payload):
        with self._lock:
            self.objects[(bucket, object_key)] = payload
            self.puts.append((bucket, object_key))
        return object()

    def get(self, bucket, object_key):
        with self._lock:
            return self.objects.get((bucket, object_key))

    def rm(self, bucket, object_key):
        with self._lock:
            if self.fail_remove:
                raise OSError("object storage delete failed")
            self.objects.pop((bucket, object_key), None)
            self.removals.append((bucket, object_key))

    def obj_exist(self, bucket, object_key):
        with self._lock:
            return (bucket, object_key) in self.objects

    def expired_keys(self, bucket, now):
        with self._lock:
            result = []
            for stored_bucket, object_key in self.objects:
                parts = object_key.split("/")
                if stored_bucket == bucket and len(parts) == 3 and datetime.fromtimestamp(int(parts[1]), timezone.utc) <= now:
                    result.append(object_key)
            return result


class FakeMetadataStore:
    def __init__(self):
        self.records = {}
        self.expiries = {}
        self.retentions = {}
        self._lock = threading.RLock()

    @contextmanager
    def lock(self, _artifact_id):
        with self._lock:
            yield

    def get(self, artifact_id):
        with self._lock:
            value = self.records.get(artifact_id)
            return json.loads(json.dumps(value)) if value is not None else None

    def put_and_schedule(self, artifact_id, record, retention_seconds, due_at):
        with self._lock:
            self.records[artifact_id] = json.loads(json.dumps(record))
            self.retentions[artifact_id] = retention_seconds
            self.expiries[artifact_id] = due_at

    def delete_and_unschedule(self, artifact_id):
        with self._lock:
            self.records.pop(artifact_id, None)
            self.retentions.pop(artifact_id, None)
            self.expiries.pop(artifact_id, None)

    def due(self, now, limit=100):
        with self._lock:
            return [artifact_id for artifact_id, due_at in self.expiries.items() if due_at <= now][:limit]

    def unschedule(self, artifact_id):
        with self._lock:
            self.expiries.pop(artifact_id, None)


@pytest.fixture(autouse=True)
def parse_scope_secret(monkeypatch):
    monkeypatch.setenv("PATENT_AGENT_PARSE_SCOPE_SECRET", SECRET)
    object_storage = FakeObjectStorage()
    metadata_store = FakeMetadataStore()
    monkeypatch.setattr(parse_only_service_module, "_default_object_storage", lambda: object_storage)
    monkeypatch.setattr(parse_only_service_module, "_default_metadata_store", lambda: metadata_store)


@pytest.fixture
def tmp_path():
    with tempfile.TemporaryDirectory(prefix="ragflow-parse-only-test-") as directory:
        yield Path(directory)


def create(service, request_scope=None, source_sha256=SOURCE_SHA256, **kwargs):
    request_scope = request_scope or scope()
    return service.create_artifact(
        filename="reference-D1.pdf", file_bytes=PDF_BYTES, source_sha256=source_sha256,
        physical_extraction_profile="mineru_pdf_v1", parse_scope=request_scope,
        scope_signature=sign_scope(canonical_json(request_scope)), **kwargs,
    )


@pytest.mark.parametrize(
    ("created_at", "expected_created_at"),
    [
        (
            datetime(2026, 8, 16, 0, 0, 0, tzinfo=timezone.utc),
            "2026-08-16T00:00:00.000000Z",
        ),
        (
            datetime(2026, 8, 16, 0, 0, 0, 123456, tzinfo=timezone.utc),
            "2026-08-16T00:00:00.123456Z",
        ),
    ],
)
def test_canonical_json_uses_fixed_six_digit_utc_datetimes_for_models(
    created_at, expected_created_at
):
    content = PhysicalExtractionContent.model_validate(
        {
            "schema_version": "patent-physical-extraction-v1",
            "source_sha256": SOURCE_SHA256,
            "physical_extraction_profile": "mineru_pdf_v1",
            **physical_parser(PDF_BYTES),
        }
    )
    envelope = PhysicalExtractionEnvelope(
        content=content,
        content_sha256=hashlib.sha256(canonical_json(content)).hexdigest(),
        scope_sha256=hashlib.sha256(
            canonical_json(ParseRequestScope.model_validate(scope()))
        ).hexdigest(),
        created_at=created_at,
    )

    assert json.loads(canonical_json(envelope))["created_at"] == expected_created_at


@pytest.mark.parametrize(
    "created_at",
    [
        datetime(2026, 8, 16, 0, 0, 0, tzinfo=timezone.utc),
        datetime(2026, 8, 16, 0, 0, 0, 123456, tzinfo=timezone.utc),
    ],
)
def test_envelope_hash_survives_store_and_get_canonical_validation(created_at):
    from flask import Blueprint, Flask

    service = ParseOnlyService(
        physical_parser=physical_parser,
        clock=lambda: created_at,
        start_janitor=False,
    )
    request_scope = scope()
    canonical_scope = canonical_json(ParseRequestScope.model_validate(request_scope))
    scope_signature = sign_scope(canonical_scope)

    api_utils = types.ModuleType("api.utils.api_utils")

    def token_required(function):
        @wraps(function)
        def decorated(*args, **kwargs):
            return function(*args, tenant_id=request_scope["tenant_id"], **kwargs)

        return decorated

    api_utils.token_required = token_required
    route_path = (
        MANAGEMENT_SERVER_ROOT.parents[1]
        / "api"
        / "apps"
        / "sdk"
        / "parse_only.py"
    )
    route_name = f"parse_only_http_test_{created_at.microsecond}"
    spec = importlib.util.spec_from_file_location(route_name, route_path)
    route = importlib.util.module_from_spec(spec)
    route.manager = Blueprint(route_name, __name__)

    original_api_utils = sys.modules.get("api.utils.api_utils")
    sys.modules["api.utils.api_utils"] = api_utils
    sys.modules[route_name] = route
    try:
        spec.loader.exec_module(route)
        route.parse_only_service = service
        app = Flask(route_name)
        app.register_blueprint(route.manager, url_prefix="/api/v1")
        client = app.test_client()

        created = client.post(
            "/api/v1/parse-only",
            data={
                "file": (BytesIO(PDF_BYTES), "reference.pdf"),
                "source_sha256": SOURCE_SHA256,
                "physical_extraction_profile": "mineru_pdf_v1",
                "parse_scope": canonical_scope.decode("utf-8"),
            },
            headers={"X-Parse-Scope-Signature": scope_signature},
        )
        summary = created.get_json()
        downloaded = client.get(
            f"/api/v1/parse-only/artifacts/{summary['artifact_id']}",
            headers={
                "X-Parse-Scope": canonical_scope.decode("utf-8"),
                "X-Parse-Scope-Signature": scope_signature,
            },
        )
    finally:
        sys.modules.pop(route_name, None)
        if original_api_utils is None:
            sys.modules.pop("api.utils.api_utils", None)
        else:
            sys.modules["api.utils.api_utils"] = original_api_utils

    assert created.status_code == 201
    assert downloaded.status_code == 200
    validated = PhysicalExtractionEnvelope.model_validate_json(downloaded.data)

    assert hashlib.sha256(canonical_json(validated)).hexdigest() == summary["envelope_sha256"]


def test_same_physical_content_has_deterministic_content_hash_and_fresh_envelope():
    timestamps = iter(
        [
            datetime(2026, 8, 14, 11, 44, tzinfo=timezone.utc),
            datetime(2026, 8, 14, 11, 45, tzinfo=timezone.utc),
            datetime(2026, 8, 14, 11, 45, 30, tzinfo=timezone.utc),
            datetime(2026, 8, 14, 11, 46, tzinfo=timezone.utc),
        ]
    )
    service = ParseOnlyService(physical_parser=physical_parser, clock=lambda: next(timestamps))

    first = create(service)
    second = create(service)

    assert first["artifact_id"] != second["artifact_id"]
    assert first["content_sha256"] == second["content_sha256"]
    assert first["envelope_sha256"] != second["envelope_sha256"]
    assert first["upstream_commit"] == "0c84e64c8dd8fe1d17988c1151e4dd817a96e60e"
    assert first["fork_patch_version"] == "patent-agent-parse-only-v1"


def test_content_hash_changes_with_source_or_extracted_block_content():
    changed_block = physical_parser(PDF_BYTES)
    changed_block["blocks"][0]["text"] = "Patent reference D1 revised"
    baseline = create(ParseOnlyService(physical_parser=physical_parser))
    changed = create(ParseOnlyService(physical_parser=lambda _: changed_block))
    changed_pdf = b"%PDF-1.7\nreference patent D2\n%%EOF"
    changed_source_sha256 = hashlib.sha256(changed_pdf).hexdigest()
    changed_source_scope = scope(source_sha256=changed_source_sha256)
    source_changed = ParseOnlyService(physical_parser=physical_parser).create_artifact(
        filename="reference-D2.pdf", file_bytes=changed_pdf, source_sha256=changed_source_sha256,
        physical_extraction_profile="mineru_pdf_v1", parse_scope=changed_source_scope,
        scope_signature=sign_scope(canonical_json(changed_source_scope)),
    )

    assert baseline["content_sha256"] != changed["content_sha256"]
    assert baseline["content_sha256"] != source_changed["content_sha256"]


@pytest.mark.parametrize(
    "filename,file_bytes,source_sha256,expected_code",
    [("reference-D1.pdf", PDF_BYTES, "0" * 64, "invalid_source_sha256"), ("reference-D1.txt", b"not a PDF", hashlib.sha256(b"not a PDF").hexdigest(), "invalid_file")],
)
def test_rejects_unverifiable_source_inputs(filename, file_bytes, source_sha256, expected_code):
    service = ParseOnlyService(physical_parser=physical_parser)
    request_scope = scope(source_sha256=source_sha256)

    with pytest.raises(ParseOnlyContractError) as error:
        service.create_artifact(
            filename=filename,
            file_bytes=file_bytes,
            source_sha256=source_sha256,
            physical_extraction_profile="mineru_pdf_v1",
            parse_scope=request_scope,
            scope_signature=sign_scope(canonical_json(request_scope)),
        )

    assert error.value.code == expected_code


def test_rejects_incorrect_claimed_content_hash():
    service = ParseOnlyService(physical_parser=physical_parser)

    with pytest.raises(ParseOnlyContractError) as error:
        create(service, expected_content_sha256="0" * 64)

    assert error.value.code == "invalid_content_sha256"


def test_scope_isolation_rejects_every_scope_field_and_forged_signature():
    service = ParseOnlyService(physical_parser=physical_parser)
    artifact = create(service)

    for field in ("tenant_id", "case_id", "owner_id", "case_corpus_version_id", "case_analysis_version_id", "reference_patent_id", "source_sha256"):
        changed_scope = scope(**{field: f"changed-{field}"})
        with pytest.raises(ParseOnlyContractError) as error:
            service.get_artifact(artifact["artifact_id"], changed_scope, sign_scope(canonical_json(changed_scope)))
        assert error.value.code == "scope_mismatch"

    with pytest.raises(ParseOnlyContractError) as error:
        service.delete_artifact(artifact["artifact_id"], scope(), "hmac-sha256=forged")
    assert error.value.code == "invalid_scope_signature"


def test_correct_scope_downloads_and_deletes_idempotently():
    service = ParseOnlyService(physical_parser=physical_parser)
    artifact = create(service)
    request_scope = scope()
    signature = sign_scope(canonical_json(request_scope))

    payload = service.get_artifact(artifact["artifact_id"], request_scope, signature)
    assert payload["content_sha256"] == artifact["content_sha256"]
    assert payload["content"]["blocks"][0]["text"] == "Patent reference D1"

    assert service.delete_artifact(artifact["artifact_id"], request_scope, signature)["status"] == "deleted"
    assert service.delete_artifact(artifact["artifact_id"], request_scope, signature)["status"] == "deleted"


def test_parse_only_service_does_not_need_embedding_or_elasticsearch_collaborators():
    service = ParseOnlyService(physical_parser=physical_parser)

    assert create(service)["status"] == "succeeded"


def test_contract_models_are_strict_finite_and_standard_json_round_trip():
    valid = {
        "schema_version": "patent-physical-extraction-v1",
        "source_sha256": SOURCE_SHA256,
        "physical_extraction_profile": "mineru_pdf_v1",
        "pages": [{"page_index": 0}],
        "blocks": [
            {
                "block_id": "block-0001",
                "page_index": 0,
                "block_type": "text",
                "text": "Patent reference D1",
                "bbox": [10.0, 20.0, 30.0, 40.0],
                "reading_order": 0,
            }
        ],
    }

    content = PhysicalExtractionContent.model_validate(valid)
    standard_json = json.dumps(content.model_dump(mode="json"), ensure_ascii=False, allow_nan=False)
    assert PhysicalExtractionContent.model_validate_json(standard_json) == content
    request_scope = ParseRequestScope.model_validate(scope())
    envelope = PhysicalExtractionEnvelope(
        content=content,
        content_sha256=hashlib.sha256(canonical_json(content)).hexdigest(),
        scope_sha256=hashlib.sha256(canonical_json(request_scope)).hexdigest(),
        created_at=datetime(2026, 8, 15, 9, 0, tzinfo=timezone.utc),
    )
    for model in (request_scope, envelope):
        serialized = json.dumps(model.model_dump(mode="json"), ensure_ascii=False, allow_nan=False)
        assert type(model).model_validate_json(serialized) == model

    with pytest.raises(Exception):
        PhysicalBlock.model_validate({**valid["blocks"][0], "page_index": "0"})
    with pytest.raises(Exception):
        PhysicalBlock.model_validate({**valid["blocks"][0], "bbox": ["10", "20", "30", "40"]})
    for non_finite in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(Exception):
            PhysicalBlock.model_validate({**valid["blocks"][0], "bbox": [10.0, 20.0, 30.0, non_finite]})
        with pytest.raises((TypeError, ValueError)):
            canonical_json({"bbox": [non_finite]})


def test_distributed_store_uses_real_server_object_key_across_service_instances():
    object_storage = FakeObjectStorage()
    metadata_store = FakeMetadataStore()
    first = ParseOnlyService(
        physical_parser=physical_parser,
        object_storage=object_storage,
        metadata_store=metadata_store,
        start_janitor=False,
    )
    second = ParseOnlyService(
        physical_parser=physical_parser,
        object_storage=object_storage,
        metadata_store=metadata_store,
        start_janitor=False,
    )

    artifact = create(first)
    record = metadata_store.get(artifact["artifact_id"])
    assert record["object_key"].startswith("parse-only/")
    assert "object_key" not in artifact
    assert "envelope" not in record
    assert "Patent reference D1" not in json.dumps(record, ensure_ascii=False)
    assert metadata_store.retentions[artifact["artifact_id"]] is None
    assert object_storage.puts == [("patent-agent-parse-only", record["object_key"])]
    assert b"Patent reference D1" in object_storage.objects[("patent-agent-parse-only", record["object_key"])]

    request_scope = scope()
    signature = sign_scope(canonical_json(request_scope))
    assert second.get_artifact(artifact["artifact_id"], request_scope, signature)["content_sha256"] == artifact["content_sha256"]
    assert second.delete_artifact(artifact["artifact_id"], request_scope, signature)["status"] == "deleted"
    assert not object_storage.objects


def test_delete_failure_keeps_retryable_scope_bound_cleanup_metadata():
    object_storage = FakeObjectStorage()
    metadata_store = FakeMetadataStore()
    service = ParseOnlyService(physical_parser=physical_parser, object_storage=object_storage, metadata_store=metadata_store)
    artifact = create(service)
    request_scope = scope()
    signature = sign_scope(canonical_json(request_scope))
    object_storage.fail_remove = True

    with pytest.raises(ParseOnlyContractError) as error:
        service.delete_artifact(artifact["artifact_id"], request_scope, signature)
    assert error.value.code == "artifact_store_unavailable"
    pending = metadata_store.get(artifact["artifact_id"])
    assert pending["lifecycle"] == "deleted"
    assert pending["cleanup_pending"] is True
    assert pending["object_key"].startswith("parse-only/")

    object_storage.fail_remove = False
    service._sweep_expired()
    assert not object_storage.objects
    completed = metadata_store.get(artifact["artifact_id"])
    assert completed["cleanup_pending"] is False
    assert "object_key" not in completed

    changed_scope = scope(case_id="case-other")
    with pytest.raises(ParseOnlyContractError) as scope_error:
        service.delete_artifact(artifact["artifact_id"], changed_scope, sign_scope(canonical_json(changed_scope)))
    assert scope_error.value.code == "scope_mismatch"


def test_expiry_encoded_object_key_cleans_orphan_after_metadata_loss():
    now = [datetime(2026, 8, 15, 9, 0, tzinfo=timezone.utc)]
    object_storage = FakeObjectStorage()
    metadata_store = FakeMetadataStore()
    service = ParseOnlyService(
        physical_parser=physical_parser,
        object_storage=object_storage,
        metadata_store=metadata_store,
        clock=lambda: now[0],
        artifact_ttl=timedelta(seconds=1),
    )
    artifact = create(service)
    metadata_store.records.pop(artifact["artifact_id"])
    now[0] += timedelta(seconds=2)

    service._sweep_expired()

    assert not object_storage.objects
    assert artifact["artifact_id"] not in metadata_store.expiries


def test_expiry_encoded_object_key_rounds_up_and_never_removes_live_payload():
    now = [datetime(2026, 8, 15, 9, 0, 0, 100000, tzinfo=timezone.utc)]
    object_storage = FakeObjectStorage()
    metadata_store = FakeMetadataStore()
    service = ParseOnlyService(
        physical_parser=physical_parser,
        object_storage=object_storage,
        metadata_store=metadata_store,
        clock=lambda: now[0],
        artifact_ttl=timedelta(milliseconds=800),
    )
    artifact = create(service)
    metadata_store.records.pop(artifact["artifact_id"])
    now[0] = datetime(2026, 8, 15, 9, 0, 0, 500000, tzinfo=timezone.utc)

    service._sweep_expired()

    assert object_storage.objects


def test_stale_delete_cannot_overwrite_concurrent_expired_transition():
    object_storage = FakeObjectStorage()
    metadata_store = FakeMetadataStore()
    service = ParseOnlyService(physical_parser=physical_parser, object_storage=object_storage, metadata_store=metadata_store)
    artifact = create(service)
    active = metadata_store.get(artifact["artifact_id"])
    expired = {
        "lifecycle": "expired",
        "scope_sha256": active["scope_sha256"],
        "tombstone_expires_at": active["expires_at"],
        "cleanup_pending": False,
    }
    metadata_store.put_and_schedule(
        artifact["artifact_id"],
        expired,
        60,
        datetime.now(timezone.utc) + timedelta(minutes=1),
    )

    with pytest.raises(ParseOnlyContractError) as error:
        service._write_tombstone(
            artifact["artifact_id"],
            active["scope_sha256"],
            "deleted",
            datetime.now(timezone.utc) + timedelta(minutes=1),
        )

    assert error.value.code == "artifact_expired"
    assert metadata_store.get(artifact["artifact_id"])["lifecycle"] == "expired"


def test_distributed_backend_init_failures_are_safe_contract_errors(monkeypatch):
    monkeypatch.setattr(parse_only_service_module, "_default_object_storage", lambda: (_ for _ in ()).throw(RuntimeError("backend init failed")))

    with pytest.raises(ParseOnlyContractError) as error:
        ParseOnlyService(physical_parser=physical_parser)

    assert error.value.code == "artifact_store_unavailable"
    assert "backend init failed" not in str(error.value)


def test_strict_minio_adapter_does_not_turn_transport_failures_into_missing_objects():
    class Client:
        def remove_object(self, *_args):
            raise OSError("MinIO unavailable")

        def stat_object(self, *_args):
            raise OSError("MinIO unavailable")

    storage = StrictMinioParseOnlyObjectStorage(Client())

    with pytest.raises(OSError, match="MinIO unavailable"):
        storage.rm("patent-agent-parse-only", "parse-only/1/object.json")
    with pytest.raises(OSError, match="MinIO unavailable"):
        storage.obj_exist("patent-agent-parse-only", "parse-only/1/object.json")


def test_redis_metadata_and_expiry_queue_are_written_in_one_transaction():
    operations = []

    class Pipeline:
        def set(self, *args, **kwargs):
            operations.append(("set", args, kwargs))
            return self

        def zadd(self, *args, **kwargs):
            operations.append(("zadd", args, kwargs))
            return self

        def execute(self):
            operations.append(("execute", (), {}))
            return [True, 1]

    class Redis:
        def pipeline(self, *, transaction):
            assert transaction is True
            operations.append(("pipeline", (), {}))
            return Pipeline()

    store = RedisParseOnlyMetadataStore(Redis())
    due_at = datetime(2026, 8, 15, 9, 15, tzinfo=timezone.utc)
    store.put_and_schedule("pe-TEST", {"lifecycle": "active"}, None, due_at)

    assert [operation[0] for operation in operations] == ["pipeline", "set", "zadd", "execute"]
    assert operations[1][2]["ex"] is None


def test_redis_lock_release_failure_is_fail_closed():
    class Lock:
        def acquire(self):
            return True

        def release(self):
            raise OSError("Redis unavailable during unlock")

    class Redis:
        def lock(self, *_args, **_kwargs):
            return Lock()

    store = RedisParseOnlyMetadataStore(Redis())

    with pytest.raises(ParseOnlyContractError) as error:
        with store.lock("pe-TEST"):
            pass

    assert error.value.code == "artifact_store_unavailable"


def test_idle_janitor_removes_expired_object_and_keeps_scope_bound_tombstone():
    now = [datetime(2026, 8, 15, 9, 0, tzinfo=timezone.utc)]
    object_storage = FakeObjectStorage()
    metadata_store = FakeMetadataStore()
    service = ParseOnlyService(
        physical_parser=physical_parser,
        object_storage=object_storage,
        metadata_store=metadata_store,
        clock=lambda: now[0],
        artifact_ttl=timedelta(milliseconds=20),
        cleanup_interval=0.01,
        start_janitor=True,
    )
    try:
        artifact = create(service)
        now[0] += timedelta(seconds=1)
        deadline = time.monotonic() + 1
        while object_storage.objects and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not object_storage.objects
        assert metadata_store.get(artifact["artifact_id"])["lifecycle"] == "expired"

        changed_scope = scope(case_id="case-other")
        with pytest.raises(ParseOnlyContractError) as error:
            service.get_artifact(artifact["artifact_id"], changed_scope, sign_scope(canonical_json(changed_scope)))
        assert error.value.code == "scope_mismatch"
    finally:
        service.stop_janitor()


def test_parser_failures_are_mapped_to_a_stable_contract_code():
    def failing_parser(_: bytes):
        raise RuntimeError("C:/temporary/mineru/workdir")

    service = ParseOnlyService(physical_parser=failing_parser)

    with pytest.raises(ParseOnlyContractError) as error:
        create(service)

    assert error.value.code == "physical_extraction_failed"


def test_malformed_physical_results_are_mapped_to_a_stable_contract_code():
    service = ParseOnlyService(physical_parser=lambda _: {"pages": [], "blocks": [{"block_id": "missing-required-fields"}]})

    with pytest.raises(ParseOnlyContractError) as error:
        create(service)

    assert error.value.code == "physical_extraction_failed"


def test_deleted_tombstone_rejects_a_different_valid_scope():
    service = ParseOnlyService(physical_parser=physical_parser)
    artifact = create(service)
    original_scope = scope()
    original_signature = sign_scope(canonical_json(original_scope))
    different_scope = scope(case_id="case-other")

    service.delete_artifact(artifact["artifact_id"], original_scope, original_signature)

    with pytest.raises(ParseOnlyContractError) as error:
        service.delete_artifact(
            artifact["artifact_id"],
            different_scope,
            sign_scope(canonical_json(different_scope)),
        )

    assert error.value.code == "scope_mismatch"


def test_expired_artifacts_are_swept_and_delete_reports_expired_lifecycle(tmp_path):
    now = [datetime(2026, 8, 14, 12, 0, tzinfo=timezone.utc)]
    service = ParseOnlyService(
        physical_parser=physical_parser,
        clock=lambda: now[0],
        artifact_ttl=timedelta(seconds=1),
        store_dir=tmp_path,
    )
    artifact = create(service)
    now[0] += timedelta(seconds=2)

    create(service)

    record_path = tmp_path / f"{artifact['artifact_id']}.json"
    assert "Patent reference D1" not in record_path.read_text(encoding="utf-8")
    with pytest.raises(ParseOnlyContractError) as error:
        service.delete_artifact(artifact["artifact_id"], scope(), sign_scope(canonical_json(scope())))
    assert error.value.code == "artifact_expired"


def test_independent_services_share_ttl_artifacts_and_scope_bound_deletion(tmp_path):
    creator = ParseOnlyService(physical_parser=physical_parser, store_dir=tmp_path)
    reader = ParseOnlyService(physical_parser=physical_parser, store_dir=tmp_path)
    artifact = create(creator)
    request_scope = scope()
    signature = sign_scope(canonical_json(request_scope))

    assert reader.get_artifact(artifact["artifact_id"], request_scope, signature)["content_sha256"] == artifact["content_sha256"]
    assert reader.delete_artifact(artifact["artifact_id"], request_scope, signature)["status"] == "deleted"


def test_stale_temporary_payloads_are_swept_without_touching_fresh_writes(tmp_path):
    now = [datetime(2026, 8, 14, 12, 0, tzinfo=timezone.utc)]
    service = ParseOnlyService(physical_parser=physical_parser, clock=lambda: now[0], artifact_ttl=timedelta(seconds=10), store_dir=tmp_path)
    stale_tmp = tmp_path / "pe-STALE.0123456789abcdef.tmp"
    fresh_tmp = tmp_path / "pe-FRESH.0123456789abcdef.tmp"
    stale_tmp.write_text("Patent reference D1", encoding="utf-8")
    fresh_tmp.write_text("Patent reference D1", encoding="utf-8")
    os.utime(stale_tmp, (now[0].timestamp() - 11, now[0].timestamp() - 11))
    os.utime(fresh_tmp, (now[0].timestamp(), now[0].timestamp()))

    create(service)

    assert not stale_tmp.exists()
    assert fresh_tmp.exists()


def test_active_writer_lock_survives_ttl_and_keeps_payload_private(tmp_path):
    now = [datetime.now(timezone.utc)]
    writer = ParseOnlyService(physical_parser=physical_parser, clock=lambda: now[0], artifact_ttl=timedelta(seconds=1), store_dir=tmp_path)
    sweeper = ParseOnlyService(physical_parser=physical_parser, clock=lambda: now[0], artifact_ttl=timedelta(seconds=1), store_dir=tmp_path)
    locked_tmp = tmp_path / "pe-LOCKED.0123456789abcdef.tmp"
    lease_path = Path(f"{locked_tmp}.lease")
    lease_descriptor = writer._acquire_writer_lease(lease_path)
    try:
        locked_tmp.write_text("Patent reference D1", encoding="utf-8")
        stale_timestamp = now[0].timestamp() - 2
        os.utime(locked_tmp, (stale_timestamp, stale_timestamp))
        os.utime(lease_path, (stale_timestamp, stale_timestamp))

        sweeper._sweep_expired()

        assert locked_tmp.exists()
        assert lease_path.exists()
        assert os.fstat(lease_descriptor).st_size >= 1
        if os.name == "posix":
            assert stat.S_IMODE(lease_path.stat().st_mode) == 0o600
    finally:
        writer._release_writer_lease(lease_descriptor)
        lease_path.unlink(missing_ok=True)


def test_writer_lease_covers_descriptor_close_to_replace_window(monkeypatch, tmp_path):
    now = [datetime.now(timezone.utc)]
    writer = ParseOnlyService(physical_parser=physical_parser, clock=lambda: now[0], artifact_ttl=timedelta(seconds=1), store_dir=tmp_path)
    sweeper = ParseOnlyService(physical_parser=physical_parser, clock=lambda: now[0], artifact_ttl=timedelta(seconds=1), store_dir=tmp_path)
    write_temporary_record = writer._write_temporary_record
    temporary_paths = []

    def write_then_sweep(temporary_path, payload):
        write_temporary_record(temporary_path, payload)
        temporary_file = Path(temporary_path)
        if not temporary_file.is_absolute():
            temporary_file = tmp_path / temporary_file
        now[0] += timedelta(seconds=2)
        sweeper._sweep_expired()
        temporary_paths.append(temporary_file)
        assert temporary_file.exists()

    monkeypatch.setattr(writer, "_write_temporary_record", write_then_sweep)

    assert create(writer)["status"] == "succeeded"
    assert len(temporary_paths) == 1
    assert not temporary_paths[0].exists()
    assert not Path(f"{temporary_paths[0]}.lease").exists()


def test_writer_lease_protects_stale_replace_window_on_windows_and_posix(monkeypatch, tmp_path):
    now = [datetime.now(timezone.utc)]
    ttl = timedelta(seconds=1)
    writer = ParseOnlyService(physical_parser=physical_parser, clock=lambda: now[0], artifact_ttl=ttl, store_dir=tmp_path)
    sweeper = ParseOnlyService(physical_parser=physical_parser, clock=lambda: now[0], artifact_ttl=ttl, store_dir=tmp_path)
    replace = parse_only_service_module.os.replace
    temporary_paths = []

    def sweep_before_replace(temporary_path, destination_path, *args, **kwargs):
        now[0] += timedelta(seconds=2)
        temporary_file = tmp_path / Path(temporary_path).name
        lease_path = Path(f"{temporary_file}.lease")
        assert datetime.fromtimestamp(temporary_file.stat().st_mtime, timezone.utc) + ttl <= now[0]
        assert datetime.fromtimestamp(lease_path.stat().st_mtime, timezone.utc) + ttl <= now[0]
        sweeper._sweep_expired()
        assert temporary_file.exists()
        assert lease_path.exists()
        temporary_paths.append(temporary_file)
        return replace(temporary_path, destination_path, *args, **kwargs)

    monkeypatch.setattr(parse_only_service_module.os, "replace", sweep_before_replace)

    assert create(writer)["status"] == "succeeded"
    assert len(temporary_paths) == 1
    assert not temporary_paths[0].exists()
    assert not Path(f"{temporary_paths[0]}.lease").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows holds open lease files against unlink")
def test_committed_windows_write_survives_concurrent_lease_cleanup(monkeypatch, tmp_path):
    now = [datetime.now(timezone.utc)]
    ttl = timedelta(seconds=1)
    writer = ParseOnlyService(physical_parser=physical_parser, clock=lambda: now[0], artifact_ttl=ttl, store_dir=tmp_path)
    sweeper = ParseOnlyService(physical_parser=physical_parser, clock=lambda: now[0], artifact_ttl=ttl, store_dir=tmp_path)
    release_writer_lease = writer._release_writer_lease
    held_probe = {"descriptor": None, "lease_path": None}

    def release_then_hold_with_sweeper(descriptor):
        release_writer_lease(descriptor)
        lease_path = next(tmp_path.glob("pe-*.tmp.lease"))
        probe_descriptor = sweeper._open_store_file(lease_path.name, os.O_RDWR)
        assert sweeper._try_lock_writer_lease(probe_descriptor)
        held_probe.update(descriptor=probe_descriptor, lease_path=lease_path)

    monkeypatch.setattr(writer, "_release_writer_lease", release_then_hold_with_sweeper)

    try:
        artifact = create(writer)

        request_scope = scope()
        signature = sign_scope(canonical_json(request_scope))
        envelope = writer.get_artifact(artifact["artifact_id"], request_scope, signature)
        record_paths = list(tmp_path.glob("pe-*.json"))

        assert artifact["status"] == "succeeded"
        assert envelope["content_sha256"] == artifact["content_sha256"]
        assert len(record_paths) == 1
        assert record_paths[0].stem == artifact["artifact_id"]
        assert json.loads(record_paths[0].read_text(encoding="utf-8"))["lifecycle"] == "active"
        assert not list(tmp_path.glob("pe-*.tmp"))
        assert held_probe["lease_path"].exists()
    finally:
        if held_probe["descriptor"] is not None:
            sweeper._unlock_writer_lease(held_probe["descriptor"])
            os.close(held_probe["descriptor"])

    now[0] += timedelta(seconds=2)
    sweeper._sweep_expired()

    assert not held_probe["lease_path"].exists()
    assert len(list(tmp_path.glob("pe-*.json"))) == 1


def test_sweeper_holds_the_probe_lock_while_removing_a_stale_pair(monkeypatch, tmp_path):
    now = datetime(2026, 8, 14, 12, 0, tzinfo=timezone.utc)
    sweeper = ParseOnlyService(physical_parser=physical_parser, clock=lambda: now, artifact_ttl=timedelta(seconds=1), store_dir=tmp_path)
    contender = ParseOnlyService(physical_parser=physical_parser, clock=lambda: now, artifact_ttl=timedelta(seconds=1), store_dir=tmp_path)
    stale_tmp = tmp_path / "pe-STALE-PAIR.0123456789abcdef.tmp"
    stale_lease = Path(f"{stale_tmp}.lease")
    stale_tmp.write_text("Patent reference D1", encoding="utf-8")
    stale_lease.write_bytes(b"\0")
    stale_timestamp = now.timestamp() - 2
    os.utime(stale_tmp, (stale_timestamp, stale_timestamp))
    os.utime(stale_lease, (stale_timestamp, stale_timestamp))
    lock_attempts = []
    unlink_path = sweeper._unlink_path

    def inspect_lock_before_unlink(path):
        if path == stale_tmp:
            descriptor = contender._open_store_file(stale_lease.name, os.O_RDWR)
            acquired = False
            try:
                acquired = contender._try_lock_writer_lease(descriptor)
                lock_attempts.append(acquired)
            finally:
                if acquired:
                    contender._unlock_writer_lease(descriptor)
                os.close(descriptor)
        unlink_path(path)

    monkeypatch.setattr(sweeper, "_unlink_path", inspect_lock_before_unlink)

    sweeper._sweep_expired()

    assert lock_attempts == [False]
    assert not stale_tmp.exists()
    assert not stale_lease.exists()


def test_stale_writer_tmp_and_lease_files_are_bounded_after_a_crash(tmp_path):
    now = [datetime(2026, 8, 14, 12, 0, tzinfo=timezone.utc)]
    service = ParseOnlyService(physical_parser=physical_parser, clock=lambda: now[0], artifact_ttl=timedelta(seconds=1), store_dir=tmp_path)
    stale_tmp = tmp_path / "pe-STALE.0123456789abcdef.tmp"
    stale_lease = Path(f"{stale_tmp}.lease")
    completed_lease = tmp_path / "pe-COMPLETED.0123456789abcdef.tmp.lease"
    stale_tmp.write_text("Patent reference D1", encoding="utf-8")
    stale_lease.write_bytes(b"\0")
    completed_lease.write_bytes(b"\0")
    for path in (stale_tmp, stale_lease, completed_lease):
        os.utime(path, (now[0].timestamp() - 2, now[0].timestamp() - 2))

    create(service)

    assert not stale_tmp.exists()
    assert not stale_lease.exists()
    assert not completed_lease.exists()


def test_failed_atomic_write_cleans_its_temporary_payload_and_uses_contract_error(monkeypatch, tmp_path):
    service = ParseOnlyService(physical_parser=physical_parser, store_dir=tmp_path)

    def fail_replace(*_args):
        raise OSError("C:/private/parse-only-store is unavailable")

    monkeypatch.setattr(parse_only_service_module.os, "replace", fail_replace)

    with pytest.raises(ParseOnlyContractError) as error:
        create(service)

    assert error.value.code == "artifact_store_unavailable"
    assert not list(tmp_path.glob("pe-*.tmp"))
    assert not list(tmp_path.glob("pe-*.lease"))


def test_store_initialization_and_read_failures_are_safe_contract_errors(monkeypatch, tmp_path):
    def fail_mkdir(*_args, **_kwargs):
        raise OSError("C:/private/parse-only-store cannot be created")

    with monkeypatch.context() as scoped_monkeypatch:
        scoped_monkeypatch.setattr(Path, "mkdir", fail_mkdir)
        with pytest.raises(ParseOnlyContractError) as initialization_error:
            ParseOnlyService(physical_parser=physical_parser, store_dir=tmp_path / "unavailable")
    assert initialization_error.value.code == "artifact_store_unavailable"

    service = ParseOnlyService(physical_parser=physical_parser, store_dir=tmp_path)
    artifact = create(service)

    def fail_read(*_args, **_kwargs):
        raise OSError("C:/private/parse-only-store record cannot be read")

    monkeypatch.setattr(Path, "read_text", fail_read)
    with pytest.raises(ParseOnlyContractError) as read_error:
        service.get_artifact(artifact["artifact_id"], scope(), sign_scope(canonical_json(scope())))
    assert read_error.value.code == "artifact_store_unavailable"
    assert "C:/private" not in str(read_error.value)


def test_store_sweep_unlink_failures_are_safe_contract_errors(monkeypatch, tmp_path):
    now = [datetime(2026, 8, 14, 12, 0, tzinfo=timezone.utc)]
    service = ParseOnlyService(physical_parser=physical_parser, clock=lambda: now[0], artifact_ttl=timedelta(seconds=1), store_dir=tmp_path)
    artifact = create(service)
    service.delete_artifact(artifact["artifact_id"], scope(), sign_scope(canonical_json(scope())))
    now[0] += timedelta(seconds=2)

    def fail_unlink(*_args, **_kwargs):
        raise OSError("C:/private/parse-only-store record cannot be removed")

    monkeypatch.setattr(Path, "unlink", fail_unlink)
    with pytest.raises(ParseOnlyContractError) as error:
        create(service)
    assert error.value.code == "artifact_store_unavailable"


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits are not a Windows contract")
def test_posix_store_and_artifact_files_are_private(tmp_path):
    service = ParseOnlyService(physical_parser=physical_parser, store_dir=tmp_path / "private-store")
    artifact = create(service)

    assert stat.S_IMODE(service._store_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((service._store_dir / f"{artifact['artifact_id']}.json").stat().st_mode) == 0o600


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits are not a Windows contract")
def test_posix_temporary_artifact_file_is_private(monkeypatch, tmp_path):
    service = ParseOnlyService(physical_parser=physical_parser, store_dir=tmp_path / "private-store")

    def inspect_temporary_file(temporary_path, _destination_path):
        temporary_file = Path(temporary_path)
        if not temporary_file.is_absolute():
            temporary_file = service._store_dir / temporary_file
        assert stat.S_IMODE(temporary_file.stat().st_mode) == 0o600
        raise OSError("replace failure")

    monkeypatch.setattr(parse_only_service_module.os, "replace", inspect_temporary_file)
    with pytest.raises(ParseOnlyContractError) as error:
        create(service)

    assert error.value.code == "artifact_store_unavailable"


def test_windows_store_policy_does_not_assert_posix_modes(monkeypatch, tmp_path):
    def unexpected_chmod(*_args, **_kwargs):
        pytest.fail("Windows store policy must not assert POSIX modes")

    monkeypatch.setattr(parse_only_service_module.os, "name", "nt")
    monkeypatch.setattr(parse_only_service_module.os, "chmod", unexpected_chmod)
    service = ParseOnlyService(physical_parser=physical_parser, store_dir=tmp_path)

    assert create(service)["status"] == "succeeded"


@pytest.mark.skipif(os.name != "posix", reason="POSIX hardening is verified on POSIX")
def test_posix_permission_hardening_failures_are_safe_contract_errors(monkeypatch, tmp_path):
    def fail_fchmod(*_args, **_kwargs):
        raise OSError("C:/private/parse-only-store permissions cannot be hardened")

    monkeypatch.setattr(parse_only_service_module.os, "fchmod", fail_fchmod)

    with pytest.raises(ParseOnlyContractError) as error:
        ParseOnlyService(physical_parser=physical_parser, store_dir=tmp_path / "private-store")

    assert error.value.code == "artifact_store_unavailable"


@pytest.mark.skipif(os.name != "posix", reason="symlink ownership protection is a POSIX contract")
def test_posix_store_symlink_is_rejected_without_changing_target_mode(tmp_path):
    target = tmp_path / "target-store"
    target.mkdir(mode=0o755)
    target.chmod(0o755)
    store_link = tmp_path / "store-link"
    store_link.symlink_to(target, target_is_directory=True)

    with pytest.raises(ParseOnlyContractError) as error:
        ParseOnlyService(physical_parser=physical_parser, store_dir=store_link)

    assert error.value.code == "artifact_store_unavailable"
    assert stat.S_IMODE(target.stat().st_mode) == 0o755


@pytest.mark.skipif(os.name != "posix", reason="symlink ownership protection is a POSIX contract")
def test_posix_store_path_replacement_is_rejected_before_subsequent_use(tmp_path):
    store_dir = tmp_path / "store"
    service = ParseOnlyService(physical_parser=physical_parser, store_dir=store_dir)
    original_store = tmp_path / "original-store"
    store_dir.rename(original_store)
    store_dir.symlink_to(original_store, target_is_directory=True)

    with pytest.raises(ParseOnlyContractError) as error:
        create(service)

    assert error.value.code == "artifact_store_unavailable"
    assert not list(original_store.glob("pe-*.json"))


def test_preserved_pdf_work_directory_is_cleaned_when_extraction_fails(monkeypatch, tmp_path):
    _load_physical_parser_module(monkeypatch, tmp_path, fail_pipeline=True)

    with pytest.raises(RuntimeError, match="MinerU failure"):
        extract_pdf_physical(PDF_BYTES, preserve_working_files=True)

    assert not (tmp_path / "parse_only_physical-test_").exists()


def _load_physical_parser_module(monkeypatch, tmp_path, fail_pipeline=False):
    package = types.ModuleType("parse_only_parser_test")
    package.__path__ = []
    package.logger = types.SimpleNamespace(info=lambda *_: None, warning=lambda *_: None, error=lambda *_: None)
    utils = types.ModuleType("parse_only_parser_test.utils")
    utils._create_task_record = lambda *_: None
    utils._update_document_progress = lambda *_args, **_kwargs: None
    utils._update_kb_chunk_count = lambda *_: None
    utils.generate_uuid = lambda: "physical-test"
    utils.get_bbox_from_block = lambda block: block["bbox"]
    excel_parser = types.ModuleType("parse_only_parser_test.excel_parser")
    excel_parser.parse_excel_file = lambda _: []
    rag_tokenizer = types.ModuleType("parse_only_parser_test.rag_tokenizer")
    rag_tokenizer.RagTokenizer = type("RagTokenizer", (), {"tokenize": lambda *_: ""})
    database = types.ModuleType("database")
    database.MINIO_CONFIG = {}
    database.get_es_client = lambda: pytest.fail("Elasticsearch must not be called")
    database.get_minio_client = lambda: pytest.fail("MinIO must not be called")

    class Dataset:
        def __init__(self, *_):
            pass

        def classify(self):
            return "text"

        def apply(self, *_args, **_kwargs):
            return types.SimpleNamespace(pipe_txt_mode=lambda _: pipe_result)

    class Reader:
        def __init__(self, *_):
            pass

        def read(self, path):
            return Path(path).read_bytes()

    class Writer:
        def __init__(self, *_):
            pass

    def get_content_list(_):
        if fail_pipeline:
            raise RuntimeError("MinerU failure")
        return [{"type": "text", "text": "Physical extraction"}]

    pipe_result = types.SimpleNamespace(
        get_content_list=get_content_list,
        get_middle_json=lambda: json.dumps({"pdf_info": [{"preproc_blocks": [{"bbox": [1, 2, 3, 4]}]}]}),
    )
    modules = {
        "parse_only_parser_test": package,
        "parse_only_parser_test.utils": utils,
        "parse_only_parser_test.excel_parser": excel_parser,
        "parse_only_parser_test.rag_tokenizer": rag_tokenizer,
        "database": database,
        "magic_pdf": types.ModuleType("magic_pdf"),
        "magic_pdf.config": types.ModuleType("magic_pdf.config"),
        "magic_pdf.config.enums": types.SimpleNamespace(SupportedPdfParseMethod=types.SimpleNamespace(OCR="ocr")),
        "magic_pdf.data": types.ModuleType("magic_pdf.data"),
        "magic_pdf.data.data_reader_writer": types.SimpleNamespace(FileBasedDataReader=Reader, FileBasedDataWriter=Writer),
        "magic_pdf.data.dataset": types.SimpleNamespace(PymuDocDataset=Dataset),
        "magic_pdf.data.read_api": types.SimpleNamespace(read_local_images=lambda _: [], read_local_office=lambda _: []),
        "magic_pdf.model": types.ModuleType("magic_pdf.model"),
        "magic_pdf.model.doc_analyze_by_custom_model": types.SimpleNamespace(doc_analyze=object()),
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)

    parser_path = Path(__file__).parents[1] / "services" / "knowledgebases" / "document_parser.py"
    spec = importlib.util.spec_from_file_location("parse_only_parser_test.document_parser", parser_path)
    parser_module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, parser_module)
    spec.loader.exec_module(parser_module)
    work_dir = tmp_path / "parse_only_physical-test_"

    def make_work_dir(**_kwargs):
        work_dir.mkdir()
        return str(work_dir)

    monkeypatch.setattr(parser_module.tempfile, "mkdtemp", make_work_dir)
    monkeypatch.setattr(parser_module.requests, "post", lambda *_args, **_kwargs: pytest.fail("Embedding HTTP must not be called"))
    return parser_module


def test_physical_pdf_extraction_does_not_call_embedding_or_elasticsearch(monkeypatch, tmp_path):
    _load_physical_parser_module(monkeypatch, tmp_path)

    result = ParseOnlyService._parse_pdf_physical(PDF_BYTES)

    assert result["blocks"] == [{"block_id": "block-000000", "page_index": 0, "block_type": "text", "text": "Physical extraction", "bbox": [1, 2, 3, 4], "reading_order": 0}]


def test_original_perform_parse_still_calls_embedding_and_elasticsearch(monkeypatch, tmp_path):
    parser_module = _load_physical_parser_module(monkeypatch, tmp_path)
    calls = {"embedding": 0, "index_created": 0, "indexed": 0}

    class StoredObject:
        def read(self):
            return PDF_BYTES

        def close(self):
            pass

    class MinioClient:
        def bucket_exists(self, _bucket):
            return True

        def get_object(self, _bucket, _object_key):
            return StoredObject()

    class Indices:
        def exists(self, *, index):
            assert index == "ragflow_tenant-demo"
            return False

        def create(self, **_kwargs):
            calls["index_created"] += 1

    class ElasticsearchClient:
        indices = Indices()

        def index(self, **_kwargs):
            calls["indexed"] += 1

    class EmbeddingResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"data": [{"embedding": [0.1, 0.2, 0.3]}]}

    def embedding_post(*_args, **_kwargs):
        calls["embedding"] += 1
        return EmbeddingResponse()

    monkeypatch.setattr(parser_module, "get_minio_client", lambda: MinioClient())
    monkeypatch.setattr(parser_module, "get_es_client", lambda: ElasticsearchClient())
    monkeypatch.setattr(parser_module.requests, "post", embedding_post)
    monkeypatch.setattr(
        parser_module,
        "extract_pdf_physical",
        lambda *_args, **_kwargs: {
            "content_list": [{"type": "text", "text": "Physical extraction"}],
            "middle_json_content": {"pdf_info": [{"preproc_blocks": [{"bbox": [1, 2, 3, 4]}]}]},
            "temp_image_dir": None,
            "temp_work_dir": None,
        },
    )

    result = parser_module.perform_parse(
        "doc-demo",
        {"kb_id": "kb-demo", "location": "reference-D1.pdf", "type": "pdf", "name": "D1"},
        {"parent_id": "source-bucket"},
        {"llm_name": "bge-m3", "api_base": "https://embedding.example/v1", "api_key": "test-key"},
        {"created_by": "tenant-demo"},
    )

    assert result == {"success": True, "chunk_count": 1}
    assert calls == {"embedding": 2, "index_created": 1, "indexed": 1}
