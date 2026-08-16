"""Discover API and SDK route modules without importing their dependencies."""

from pathlib import Path


def search_pages_path(pages_dir: Path) -> list[Path]:
    app_path_list = [
        path for path in pages_dir.glob("*_app.py") if not path.name.startswith(".")
    ]
    api_path_list = [
        path for path in pages_dir.glob("*sdk/*.py") if not path.name.startswith(".")
    ]
    app_path_list.extend(api_path_list)
    return app_path_list
