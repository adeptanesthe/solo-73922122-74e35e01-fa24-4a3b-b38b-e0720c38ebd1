"""运行配置。

数据库路径每次调用时读取环境变量，方便测试通过 NFT_DB_PATH 指向临时库，
也方便 Docker Compose 把库文件放到挂载卷 /data/nft.db。
"""
from __future__ import annotations

import os
from pathlib import Path


def db_path() -> Path:
    return Path(os.getenv("NFT_DB_PATH", "data/nft.db"))


def host() -> str:
    return os.getenv("NFT_HOST", "0.0.0.0")


def port() -> int:
    return int(os.getenv("NFT_PORT", "8000"))
