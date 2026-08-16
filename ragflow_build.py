"""Dependency-free PEP 517 backend for reproducible offline wheels."""

from __future__ import annotations

import ast
import base64
import hashlib
import re
import zipfile
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent
DIST_NAME = "ragflow"
DIST_VERSION = "0.18.0"
DIST_INFO = f"{DIST_NAME}-{DIST_VERSION}.dist-info"
WHEEL_NAME = f"{DIST_NAME}-{DIST_VERSION}-py3-none-any.whl"
PACKAGE_ROOTS = (
    (PROJECT_ROOT / "agent", "agent"),
    (PROJECT_ROOT / "agentic_reasoning", "agentic_reasoning"),
    (PROJECT_ROOT / "api", "api"),
    (PROJECT_ROOT / "flask_session", "flask_session"),
    (PROJECT_ROOT / "graphrag", "graphrag"),
    (PROJECT_ROOT / "intergrations", "intergrations"),
    (PROJECT_ROOT / "rag", "rag"),
    (PROJECT_ROOT / "sdk", "sdk"),
    (PROJECT_ROOT / "management" / "server" / "ragflow_parse_only", "ragflow_parse_only"),
)


def get_requires_for_build_wheel(config_settings=None):
    return []


def prepare_metadata_for_build_wheel(metadata_directory, config_settings=None):
    dist_info_dir = Path(metadata_directory) / DIST_INFO
    dist_info_dir.mkdir(parents=True, exist_ok=True)
    _write_metadata_files(dist_info_dir)
    return DIST_INFO


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    wheel_path = Path(wheel_directory) / WHEEL_NAME
    files = list(_package_files())
    metadata = _metadata().encode("utf-8")
    wheel = _wheel_metadata().encode("utf-8")
    files.extend(((f"{DIST_INFO}/METADATA", metadata), (f"{DIST_INFO}/WHEEL", wheel)))

    records = [_record_line(path, payload) for path, payload in files]
    records.append(f"{DIST_INFO}/RECORD,,")
    files.append((f"{DIST_INFO}/RECORD", ("\n".join(records) + "\n").encode("utf-8")))

    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path, payload in files:
            archive.writestr(path, payload)
    return WHEEL_NAME


def _package_files():
    for source_root, wheel_root in PACKAGE_ROOTS:
        if not source_root.is_dir():
            continue
        for path in source_root.rglob("*"):
            if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
                continue
            relative_path = path.relative_to(source_root).as_posix()
            yield f"{wheel_root}/{relative_path}", path.read_bytes()


def _write_metadata_files(dist_info_dir: Path) -> None:
    (dist_info_dir / "METADATA").write_text(_metadata(), encoding="utf-8")
    (dist_info_dir / "WHEEL").write_text(_wheel_metadata(), encoding="utf-8")
    (dist_info_dir / "RECORD").write_text("", encoding="utf-8")


def _metadata() -> str:
    pyproject = (PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    requires_python = _single_line_value(pyproject, "requires-python")
    dependencies = _string_array(pyproject, "dependencies")
    lines = [
        "Metadata-Version: 2.1",
        f"Name: {DIST_NAME}",
        f"Version: {DIST_VERSION}",
        "Summary: RAGFlow document understanding runtime",
        f"Requires-Python: {requires_python}",
    ]
    lines.extend(f"Requires-Dist: {dependency}" for dependency in dependencies)
    return "\n".join(lines) + "\n"


def _single_line_value(pyproject: str, key: str) -> str:
    match = re.search(rf"^{re.escape(key)}\s*=\s*(.+)$", pyproject, re.MULTILINE)
    if match is None:
        raise ValueError(f"Missing {key} in pyproject.toml")
    return ast.literal_eval(match.group(1))


def _string_array(pyproject: str, key: str) -> list[str]:
    match = re.search(rf"^{re.escape(key)}\s*=\s*\[(.*?)^\]", pyproject, re.MULTILINE | re.DOTALL)
    if match is None:
        raise ValueError(f"Missing {key} in pyproject.toml")
    return [ast.literal_eval(line.rstrip(",")) for line in match.group(1).splitlines() if line.strip()]


def _wheel_metadata() -> str:
    return "Wheel-Version: 1.0\nGenerator: ragflow_build\nRoot-Is-Purelib: true\nTag: py3-none-any\n"


def _record_line(path: str, payload: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).decode("ascii").rstrip("=")
    return f"{path},sha256={digest},{len(payload)}"
