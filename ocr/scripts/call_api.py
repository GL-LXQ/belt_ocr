import sys
import json
import time
import requests
from pathlib import Path


# 将命令行图片路径转换为绝对路径。
image_path = Path(sys.argv[1]).expanduser().resolve()

# 调用本机 OCR 服务并记录请求耗时。
start = time.perf_counter()

response = requests.post(
    "http://127.0.0.1:8000/ocr",
    json={
        "image_path": str(image_path)
    },
    timeout=30
)

elapsed = time.perf_counter() - start

# 输出识别结果和请求耗时。
result = response.json()

print(
    json.dumps(
        result,
        ensure_ascii=False,
        indent=4
    )
)

print(f"\n总耗时: {elapsed:.3f} 秒")
print(f"总耗时: {elapsed * 1000:.1f} ms")
