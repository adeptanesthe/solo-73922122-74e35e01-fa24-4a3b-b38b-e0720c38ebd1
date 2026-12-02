"""pytest 公共配置：每个测试会话使用独立临时 SQLite 库。

必须在导入 app.* 之前设置 NFT_DB_PATH（config 在每次连接时读取）。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP_DIR = Path(tempfile.mkdtemp(prefix="nft-pack-pytest-"))
os.environ.setdefault("NFT_DB_PATH", str(_TMP_DIR / "pytest.db"))
