import hashlib
import importlib.util
import json
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from management.server.services.knowledgebases.parse_only_service import (
    ParseOnlyContractError,
    ParseOnlyService,
    canonical_json,
    sign_scope,
)


PDF_BYTES = b"%PDF-1.7\nreference patent D1\n%%EOF"
SOURCE_SHA256 = hashlib.sha256(PDF_BYTES).hexdigest()
SECRET = "parse-only-test-secret"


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


@pytest.fixture(autouse=True)
def parse_scope_secret(monkeypatch, tmp_path):
    monkeypatch.setenv("PATENT_AGENT_PARSE_SCOPE_SECRET", SECRET)
    monkeypatch.setenv("PATENT_AGENT_PARSE_ONLY_STORE_DIR", str(tmp_path / "shared-store"))


def create(service, request_scope=None, source_sha256=SOURCE_SHA256, **kwargs):
    request_scope = request_scope or scope()
    return service.create_artifact(
        filename="reference-D1.pdf", file_bytes=PDF_BYTES, source_sha256=source_sha256,
        physical_extraction_profile="mineru_pdf_v1", parse_scope=request_scope,
        scope_signature=sign_scope(canonical_json(request_scope)), **kwargs,
    )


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


def test_preserved_pdf_work_directory_is_cleaned_when_extraction_fails(monkeypatch, tmp_path):
    parser_module = _load_physical_parser_module(monkeypatch, tmp_path, fail_pipeline=True)

    with pytest.raises(RuntimeError, match="MinerU failure"):
        parser_module.extract_pdf_physical(PDF_BYTES, preserve_working_files=True)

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
    parser_module = _load_physical_parser_module(monkeypatch, tmp_path)

    result = parser_module.extract_pdf_physical(PDF_BYTES)

    assert result["blocks"] == [{"block_id": "block-000000", "page_index": 0, "block_type": "text", "text": "Physical extraction", "bbox": [1, 2, 3, 4], "reading_order": 0}]
