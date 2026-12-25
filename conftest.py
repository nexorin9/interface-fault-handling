"""让 pytest 无需安装即可导入 src/ 下的产品包。

产品代码本身不依赖本文件；正式部署走 `pip install -e . --no-deps`。
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
