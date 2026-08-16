"""Pure MinerU PDF physical extraction shared by API and legacy parsing."""

import json
import os
import shutil
import tempfile
import uuid
from collections.abc import Callable
from typing import Any


def _bbox_from_block(block: Any) -> list[int | float]:
    if not isinstance(block, dict):
        return [0, 0, 0, 0]
    bbox = block.get("bbox")
    if isinstance(bbox, list) and len(bbox) == 4 and all(isinstance(value, (int, float)) for value in bbox):
        return bbox
    return [0, 0, 0, 0]


def extract_pdf_physical(
    file_content: bytes,
    doc_id: str | None = None,
    progress_callback: Callable[[float, str], None] | None = None,
    preserve_working_files: bool = False,
) -> dict[str, Any]:
    """Extract PDF pages and blocks without embedding or indexing."""
    if not file_content.startswith(b"%PDF-"):
        raise ValueError("PDF bytes are required")

    # Keep MinerU optional at module-import time so the API can register its
    # routes before the first parse request loads the parser runtime.
    from magic_pdf.config.enums import SupportedPdfParseMethod
    from magic_pdf.data.data_reader_writer import FileBasedDataReader, FileBasedDataWriter
    from magic_pdf.data.dataset import PymuDocDataset
    from magic_pdf.model.doc_analyze_by_custom_model import doc_analyze

    work_id = doc_id or uuid.uuid4().hex
    work_dir = tempfile.mkdtemp(prefix=f"parse_only_{work_id}_")
    pdf_path = os.path.join(work_dir, "source.pdf")
    image_dir = os.path.join(work_dir, "images")

    def progress(value: float, message: str) -> None:
        if progress_callback:
            progress_callback(value, message)

    completed = False
    try:
        with open(pdf_path, "wb") as file_obj:
            file_obj.write(file_content)
        progress(0.3, "Using MinerU parser")
        reader = FileBasedDataReader("")
        dataset = PymuDocDataset(reader.read(pdf_path))
        is_ocr = dataset.classify() == SupportedPdfParseMethod.OCR
        progress(0.4, "Parsing PDF")
        inference = dataset.apply(doc_analyze, ocr=is_ocr)
        os.makedirs(image_dir, exist_ok=True)
        writer = FileBasedDataWriter(image_dir)
        pipe_result = inference.pipe_ocr_mode(writer) if is_ocr else inference.pipe_txt_mode(writer)
        progress(0.8, "Extracting physical content")
        content_list = pipe_result.get_content_list(os.path.basename(image_dir))
        middle_json_content = json.loads(pipe_result.get_middle_json())

        page_data = middle_json_content.get("pdf_info", []) if isinstance(middle_json_content, dict) else []
        block_locations = [
            (page_index, _bbox_from_block(block))
            for page_index, page in enumerate(page_data)
            for block in page.get("preproc_blocks", [])
        ]

        blocks = []
        for reading_order, item in enumerate(content_list):
            page_index, bbox = block_locations[reading_order] if reading_order < len(block_locations) else (0, [0, 0, 0, 0])
            text = item.get("text", "")
            if item.get("type") == "table":
                caption = item.get("table_caption", [])
                text = (" ".join(caption) if isinstance(caption, list) else str(caption or "")) + item.get("table_body", "")
            blocks.append(
                {
                    "block_id": f"block-{reading_order:06d}",
                    "page_index": page_index,
                    "block_type": item.get("type", "text"),
                    "text": text,
                    "bbox": bbox,
                    "reading_order": reading_order,
                }
            )

        pages = [{"page_index": index} for index in range(max(len(page_data), 1 if blocks else 0))]
        result = {
            "pages": pages,
            "blocks": blocks,
            "content_list": content_list,
            "middle_json_content": middle_json_content,
            "temp_image_dir": image_dir,
            "temp_work_dir": work_dir,
        }
        if preserve_working_files:
            completed = True
            return result
        return {"pages": pages, "blocks": blocks}
    finally:
        if not preserve_working_files or not completed:
            shutil.rmtree(work_dir, ignore_errors=True)
