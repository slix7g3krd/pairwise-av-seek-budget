#!/usr/bin/env python3
"""仓库内一键自检：六个音画寻址故障修复组 + prepare/process/reset 契约。

运行：
    python3 scripts/selfcheck.py
    python3 -I scripts/selfcheck.py

退出码 0 表示全部检查通过；任何断言失败返回 1。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from desktop.pipeline import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(["selfcheck"]))
