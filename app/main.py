"""应用入口：python -m app.main"""

from __future__ import annotations

import logging

import uvicorn

from .api import create_app
from .config import Config, load_config
from .crawler import Crawler
from .db import Database
from .jobs import JobManager
from .station import load_station_index


def build_app(config: Config | None = None):
    config = config or load_config()
    config.ensure_dirs()
    db = Database(config.db_path)
    db.init()
    db.mark_interrupted_jobs()
    index = load_station_index(config, db)
    crawler = Crawler(index.by_city, index.by_code, config)
    job_manager = JobManager(db, index, crawler, config)
    app = create_app(config, db, index, crawler, job_manager)
    return app, config, db, index, crawler, job_manager


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app, config, *_ = build_app()
    print(f"界面已启动: http://{config.host}:{config.port}/  （Ctrl+C 退出）", flush=True)
    uvicorn.run(app, host=config.host, port=config.port, log_level="warning")


if __name__ == "__main__":
    main()
