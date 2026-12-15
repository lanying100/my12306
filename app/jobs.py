"""持久化查询任务 + 后台执行线程（全局单搜索串行执行）。"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from typing import Any, Optional

from .crawler import RateLimitError
from .search import SearchError, SearchParams, normalize_params, search_transfers

logger = logging.getLogger(__name__)


class JobManager:
    def __init__(self, db, index, crawler, config):
        self.db = db
        self.index = index
        self.crawler = crawler
        self.config = config
        self._search_lock = threading.Lock()
        self._threads: dict[str, threading.Thread] = {}

    def create_job(self, params: Any) -> str:
        sp = normalize_params(params)
        job_id = uuid.uuid4().hex[:12]
        self.db.create_job(job_id, sp.to_dict())
        thread = threading.Thread(
            target=self._run, args=(job_id, sp), daemon=True, name=f"search-{job_id}"
        )
        self._threads[job_id] = thread
        thread.start()
        return job_id

    def _run(self, job_id: str, params: SearchParams) -> None:
        try:
            with self._search_lock:
                self.db.update_job(
                    job_id, status="running", stage="准备", label="开始查询", done=0, total=1
                )
                last = {"t": 0.0, "stage": None, "label": None}

                def progress(stage: str, label: str, done: int, total: int) -> None:
                    now = time.monotonic()
                    if (
                        stage != last["stage"]
                        or label != last["label"]
                        or done >= total
                        or now - last["t"] >= 0.25
                    ):
                        last["t"] = now
                        last["stage"] = stage
                        last["label"] = label
                        try:
                            self.db.update_job(
                                job_id,
                                stage=stage,
                                label=label,
                                done=int(done),
                                total=int(total),
                            )
                        except Exception as exc:  # noqa: BLE001 - 进度写入失败不影响查询
                            logger.warning("更新任务进度失败: %s", exc)

                result = search_transfers(
                    self.index, self.crawler, self.db, params, self.config, progress=progress
                )
                self.db.finish_job(job_id, result)
        except (SearchError, RateLimitError) as exc:
            self.db.fail_job(job_id, str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.exception("查询任务 %s 异常", job_id)
            self.db.fail_job(job_id, f"查询失败：{type(exc).__name__}: {exc}")
        finally:
            self._threads.pop(job_id, None)

    def get_job_status(self, job_id: str) -> Optional[dict[str, Any]]:
        job = self.db.get_job(job_id)
        if job is None:
            return None
        return {
            "status": job["status"],
            "stage": job["stage"],
            "label": job["label"],
            "done": job["done"],
            "total": job["total"],
            "elapsed": round(time.time() - job["created_at"], 1),
            "error": job["error"],
        }
