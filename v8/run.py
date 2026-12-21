# -*- coding: utf-8 -*-
"""
在 PyCharm 里右键 Run 即可，等价于命令行：
    uvicorn api.main:app --reload --port 8000

启动后浏览器打开 http://127.0.0.1:8000/
"""
import sys
from pathlib import Path

# 把 v8 根目录塞进 sys.path，保证无论从哪运行都能 import api 包
ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import uvicorn

if __name__ == "__main__":
    print("=" * 56)
    print("  v8 启动中…  浏览器打开 http://127.0.0.1:8000/")
    print("  停止：Ctrl+C")
    print("=" * 56)
    uvicorn.run("api.main:app", host="127.0.0.1", port=8000, reload=True)