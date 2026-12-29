import argparse
import os
from pathlib import Path

import uvicorn

from mini_claude.web.app import HOST, ORIGIN, create_app

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="MiniClaude 本地工作台")
    parser.add_argument("--mock", action="store_true", help="使用离线模拟模型")
    mode = "mock" if parser.parse_args().mock else "live"
    if not Path("web/dist/index.html").is_file():
        raise SystemExit("请先在项目根目录执行 npm --prefix web run build")
    app = create_app(
        Path(".mini-demo") / mode,
        mode=mode,
        env_file=Path(".env"),
        origin=os.getenv("MINI_WEB_ORIGIN", ORIGIN),
    )
    uvicorn.run(app, host=HOST, port=8000, access_log=False)
