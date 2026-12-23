"""PC 独立版入口：后台启动本地服务并在系统托盘常驻，自动打开默认浏览器。"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import socket
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
from pathlib import Path

APP_TITLE = "城际换乘查询"


def _resource_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    return Path(__file__).resolve().parent.parent


def _prepare_data_dir() -> Path:
    if getattr(sys, "frozen", False) and not os.environ.get("MY12306_DATA_DIR"):
        local_app_data = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        os.environ["MY12306_DATA_DIR"] = str(Path(local_app_data) / "my12306" / "data")
    data_dir = Path(os.environ.get("MY12306_DATA_DIR") or (_resource_dir() / "data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def _setup_logging(data_dir: Path) -> Path:
    log_path = data_dir / "my12306.log"
    try:
        logging.basicConfig(
            filename=str(log_path),
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(message)s",
            encoding="utf-8",
        )
    except Exception:
        pass
    return log_path


def _log(message: str) -> None:
    logging.info(message)
    stream = getattr(sys, "stdout", None)
    if stream is not None:
        try:
            print(message, flush=True)
        except Exception:
            pass


def _show_error(title: str, message: str) -> None:
    logging.error("%s: %s", title, message)
    if os.name == "nt":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(0, message, title, 0x10)
            return
        except Exception:
            pass
    stream = getattr(sys, "stdout", None)
    if stream is not None:
        print(f"{title}: {message}", flush=True)


def _app_version() -> str:
    try:
        from app import __version__

        return str(__version__)
    except Exception:
        return ""


def _prepare_env() -> int:
    preferred = 8765
    raw = os.environ.get("MY12306_PORT")
    if raw and raw.strip().isdigit():
        preferred = int(raw.strip())

    existing = _existing_app_url(preferred)
    if existing:
        _log(f"检测到同版本服务已在运行：{existing}")
        if not os.environ.get("MY12306_NO_BROWSER"):
            webbrowser.open(existing)
        raise SystemExit(0)

    port = _pick_port(preferred)
    if port != preferred:
        _log(f"端口 {preferred} 已被其他程序占用，改用端口 {port}")
    os.environ["MY12306_HOST"] = "0.0.0.0"
    os.environ["MY12306_PORT"] = str(port)
    return port


def _existing_app_url(port: int) -> str | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1.0) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8"))
        if not isinstance(data, dict):
            return None
        if "station_count" not in data or "city_count" not in data:
            return None
        version = _app_version()
        if version and data.get("version") != version:
            # 旧版本进程仍在运行时不复用，避免打开旧页面
            return None
        return f"http://127.0.0.1:{port}/"
    except Exception:
        return None


def _pick_port(preferred: int) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("0.0.0.0", preferred))
            return preferred
        except OSError:
            pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("0.0.0.0", 0))
        return sock.getsockname()[1]


def _lan_ips() -> list[str]:
    candidates: list[str] = []
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            candidates.append(sock.getsockname()[0])
        finally:
            sock.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            candidates.append(info[4][0])
    except OSError:
        pass
    result: list[str] = []
    for raw in candidates:
        try:
            addr = ipaddress.ip_address(raw)
        except ValueError:
            continue
        if addr.version != 4 or addr.is_loopback or addr.is_link_local or addr.is_unspecified:
            continue
        if not addr.is_private:
            continue
        ip = str(addr)
        if ip not in result:
            result.append(ip)
    return result


def _set_console_title() -> None:
    if os.name != "nt" or getattr(sys, "stdout", None) is None:
        return
    try:
        import ctypes

        ctypes.windll.kernel32.SetConsoleTitleW(f"{APP_TITLE} - 关闭本窗口即退出")
    except Exception:
        pass


def _copy_to_clipboard(text: str) -> None:
    try:
        import tkinter

        root = tkinter.Tk()
        root.withdraw()
        root.clipboard_clear()
        root.clipboard_append(text)
        root.update()
        root.destroy()
    except Exception as exc:
        logging.debug("复制到剪贴板失败: %s", exc)


def _run_tray(url: str, server, port: int) -> None:
    import pystray
    from PIL import Image

    icon_path = _resource_dir() / "icon.png"
    if icon_path.exists():
        image = Image.open(icon_path).convert("RGBA")
    else:
        image = Image.new("RGBA", (64, 64), (37, 99, 235, 255))

    def on_open(icon, item):
        webbrowser.open(url)

    def on_copy(icon, item):
        _copy_to_clipboard(url)

    def on_exit(icon, item):
        server.should_exit = True
        icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem("打开查询页面", on_open, default=True),
        pystray.MenuItem("复制本机地址", on_copy),
        pystray.MenuItem("退出程序", on_exit),
    )
    icon = pystray.Icon("my12306", image, f"{APP_TITLE} - 右键可退出", menu)
    try:
        icon.notify("程序已在后台运行，右键任务栏托盘图标可退出。", APP_TITLE)
    except Exception:
        pass
    _log("系统托盘图标已启动")
    icon.run()
    server.should_exit = True


def main() -> None:
    data_dir = _prepare_data_dir()
    _setup_logging(data_dir)
    port = _prepare_env()
    console = getattr(sys, "stdout", None) is not None
    if console:
        _set_console_title()

    root = _resource_dir()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

    try:
        import uvicorn
        from app.main import build_app

        app, _config, *_ = build_app()
        server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=port, log_level="warning"))
        thread = threading.Thread(target=server.run, name="my12306-server", daemon=True)
        thread.start()

        for _ in range(120):
            if _existing_app_url(port):
                break
            if not thread.is_alive():
                raise RuntimeError("本地服务启动失败")
            time.sleep(0.25)
        else:
            raise RuntimeError("本地服务启动超时")

        url = f"http://127.0.0.1:{port}/"
        _log(f"{APP_TITLE}已启动：{url}")
        for ip in _lan_ips():
            _log(f"手机访问（同一 Wi-Fi）：http://{ip}:{port}/")
        _log("手机扫码入口在页面右上角「手机访问」。")
        if not os.environ.get("MY12306_NO_BROWSER"):
            webbrowser.open(url)

        no_tray = os.environ.get("MY12306_NO_TRAY") == "1"
        if not no_tray and os.name == "nt":
            try:
                _run_tray(url, server, port)
                return
            except Exception as exc:
                logging.exception("启动系统托盘失败")
                if not console:
                    _show_error(APP_TITLE, f"启动系统托盘失败：{exc}")
                    server.should_exit = True
                    return

        try:
            while thread.is_alive():
                time.sleep(0.5)
        except KeyboardInterrupt:
            server.should_exit = True
            thread.join(timeout=5)
    except SystemExit:
        raise
    except Exception as exc:
        logging.exception("启动失败")
        _log(traceback.format_exc())
        _show_error(APP_TITLE, f"启动失败：{exc}\n\n详细信息已记录到：{data_dir / 'my12306.log'}")


if __name__ == "__main__":
    main()
