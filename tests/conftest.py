"""pytest 公共夹具：每个测试使用独立临时 SQLite 数据库。"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

# 导入 app 前给一个兜底路径；具体每个测试由 db_path 夹具 monkeypatch。
os.environ.setdefault(
    "CUTTING_DB", str(Path(tempfile.gettempdir()) / "cutting_pytest_default.db")
)


@pytest.fixture()
def db_path(tmp_path, monkeypatch) -> str:
    path = tmp_path / "test_cutting.db"
    monkeypatch.setenv("CUTTING_DB", str(path))
    from app.db import init_db

    init_db(str(path))
    return str(path)


@pytest.fixture()
def client(db_path):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as test_client:
        yield test_client
