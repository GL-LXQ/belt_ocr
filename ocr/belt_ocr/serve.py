from __future__ import annotations

import argparse

import uvicorn

from .api import create_app
from .config import load_config


def main():
    # 读取命令行指定的配置路径。
    parser = argparse.ArgumentParser(description="启动皮带字符识别服务")
    parser.add_argument("--config", default="config.yaml", help="配置文件路径")
    args = parser.parse_args()

    # 加载配置并创建识别服务。
    cfg = load_config(args.config)
    app = create_app(config=cfg)
    # 使用单个服务进程，避免每个进程重复加载一份模型。
    uvicorn.run(app, host=cfg.server.host, port=cfg.server.port, log_level=cfg.server.log_level, workers=1)


if __name__ == "__main__":
    main()
