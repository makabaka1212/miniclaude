from pathlib import Path

import uvicorn

from kama_claude.web.app import HOST, create_app

if __name__ == "__main__":
    if not Path("web/dist/index.html").is_file():
        raise SystemExit("请先在项目根目录执行 npm --prefix web run build")
    uvicorn.run(create_app(Path(".kama-demo")), host=HOST, port=8000, access_log=False)
