import os
import sys

# 以 `python -I` 运行时不会把当前目录加入 sys.path，这里显式加入后端根。
BACKEND_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_ROOT not in sys.path:
    sys.path.insert(0, BACKEND_ROOT)
