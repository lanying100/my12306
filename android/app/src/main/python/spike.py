"""阶段 0 依赖验证入口：导入框架、SQLite、访问 12306、启动 uvicorn 本地服务。"""

import json
import os
import sqlite3
import sys
import threading
import time
import traceback
import urllib.request

PORT = 8765
LINES = []


def log(msg):
    print("[SPIKE]", msg, flush=True)
    LINES.append(str(msg))


def test_imports():
    info = {"python": sys.version.split()[0]}
    import fastapi
    import starlette
    import pydantic
    import uvicorn

    info["fastapi"] = fastapi.__version__
    info["uvicorn"] = uvicorn.__version__
    info["pydantic"] = pydantic.__version__
    info["starlette"] = starlette.__version__
    log("versions: " + json.dumps(info))


def test_sqlite(home):
    data_dir = os.path.join(home, "data")
    os.makedirs(data_dir, exist_ok=True)
    path = os.path.join(data_dir, "spike.db")
    con = sqlite3.connect(path)
    con.execute("create table if not exists t (id integer primary key, v text)")
    con.execute("insert into t (v) values ('ok')")
    con.commit()
    row = con.execute("select v from t order by id desc limit 1").fetchone()
    con.close()
    log("sqlite ok: %s -> %s" % (path, row[0] if row else None))


def test_12306():
    url = "https://kyfw.12306.cn/otn/resources/js/framework/station_name.js"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=25) as resp:
        data = resp.read()
    log("12306 station_name.js ok: %d bytes" % len(data))


def start_backend(home, port=PORT):
    os.environ["MY12306_DATA_DIR"] = os.path.join(home, "data")
    os.environ["MY12306_HOST"] = "127.0.0.1"
    os.environ["MY12306_PORT"] = str(port)

    import uvicorn
    from app.main import build_app

    app, *_ = build_app()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    th = threading.Thread(target=server.run, name="uvicorn", daemon=True)
    th.start()
    log("uvicorn started on 127.0.0.1:%d" % port)

    for _ in range(60):
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/api/health" % port, timeout=2) as r:
                body = r.read().decode("utf-8", "replace")
                log("health %s %s" % (r.status, body[:120]))
                return
        except Exception:
            time.sleep(0.25)
    log("health check failed: server not responding")


def ensure_app_server(home, port=PORT):
    """供安卓 WebView 启动本地服务：已在运行则直接复用，否则启动后返回访问地址。"""
    url = "http://127.0.0.1:%d/" % port
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/health" % port, timeout=1) as resp:
            if resp.status == 200:
                return url
    except Exception:
        pass
    os.environ.setdefault("HOME", home)
    start_backend(home, port)
    return url


def run_with_home(home):
    try:
        os.environ.setdefault("HOME", home)
        test_imports()
        test_sqlite(home)
        try:
            test_12306()
        except Exception as exc:
            log("12306 fetch failed: %r" % (exc,))
        start_backend(home)
        log("SPIKE DONE")
    except Exception:
        log("SPIKE ERROR:\n" + traceback.format_exc())
    return "\n".join(LINES)
