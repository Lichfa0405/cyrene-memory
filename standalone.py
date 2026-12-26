"""Run Cyrene Memory in a local browser without AstrBot."""

from __future__ import annotations

import argparse
import sys
import asyncio
import hmac
import json
import logging
import os
import secrets
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from urllib.parse import parse_qs, urlsplit

# 启动横幅独占 stdout：插件模块在 import 阶段就会把工具清单打到 stdout，
# 必须在这之前就把标准输出改道，否则启动脚本读到的首行永远是日志。
_BANNER_OUT = sys.stdout
if __name__ == "__main__":
    # 只有被当作命令行程序启动时才改道；
    # 被 import 时不能动全局 stdout，否则宿主与测试拿不到自己的输出。
    sys.stdout = sys.stderr

# Support `python standalone.py` regardless of the checkout's directory name.
ROOT = Path(__file__).resolve().parent
if not __package__:
    __package__ = "_cyrene_memory_local"
    package = ModuleType(__package__)
    package.__path__ = [str(ROOT)]
    sys.modules[__package__] = package

from .page_api import PAGE_API_PREFIX
from .remote_memory import BRIDGE_PATH
from .standalone_app import LocalChat
from .standalone_model import ModelError

_STATIC_FILES = {
    "/": ("standalone_chat.html", "text/html; charset=utf-8"),
    "/dashboard": ("pages/dashboard/index.html", "text/html; charset=utf-8"),
    "/local-dashboard.js": (
        "standalone_dashboard.js",
        "text/javascript; charset=utf-8",
    ),
}
LOG = logging.getLogger("cyrene_memory")


class LocalHTTPServer(ThreadingHTTPServer):
    def __init__(self, port, chat):
        super().__init__(("127.0.0.1", port), LocalRequestHandler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.host}"
        self.token = secrets.token_urlsafe(32)
        self.chat = chat
        self.loop = asyncio.get_running_loop()

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(15)
        return connection, address


class LocalRequestHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        # Paths can contain user-controlled values. Keep them out of the logs.
        pass

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def _handle(self, method):
        if self.headers.get("Host") != self.server.host:
            self._json(403, {"error": "请使用启动时给出的本机地址。"})
            return
        url = urlsplit(self.path)
        if url.path == BRIDGE_PATH:
            self._bridge(method)
            return
        if method == "POST" and url.path == "/api/pilot/owner":
            self._pilot_owner()
            return
        if method == "GET" and url.path in _STATIC_FILES:
            name, content_type = _STATIC_FILES[url.path]
            body = (ROOT / name).read_bytes()
            if url.path == "/dashboard":
                bridge = b'<script src="/local-dashboard.js"></script>'
                body = body.replace(
                    b'<script type="module">', bridge + b'<script type="module">', 1
                )
            self._send(200, content_type, body)
            return
        # Referrer-Policy can suppress Origin on same-origin browser requests.
        if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
            self._json(403, {"error": "仅允许本机页面访问。"})
            return
        if self.headers.get("Origin") not in (
            None,
            self.server.origin,
        ) or not hmac.compare_digest(
            self.headers.get("Authorization", "").encode("utf-8"),
            f"Bearer {self.server.token}".encode("ascii"),
        ):
            self._json(403, {"error": "请用本次启动时给出的链接。"})
            return
        try:
            self._route(method, url)
        except (TypeError, ValueError) as exc:
            self._json(400, {"error": str(exc)})
        except KeyError:
            self._json(404, {"error": "找不到这个入口。"})
        except ModelError as exc:
            self._json(502, {"error": str(exc)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            LOG.exception("本机请求处理失败")
            self._json(500, {"error": "本机请求处理失败，请检查终端日志。"})

    def _bridge(self, method):
        token = self.server.chat.bridge_token
        if (
            method != "POST"
            or not token
            or self.headers.get("Origin") is not None
            or self.headers.get("Sec-Fetch-Site") is not None
            or not hmac.compare_digest(
                self.headers.get("Authorization", "").encode("utf-8"),
                f"Bearer {token}".encode("ascii"),
            )
        ):
            self._json(403, {"error": "记忆桥接请求未获授权。"})
            return
        try:
            self._json(
                200, self._run(self.server.chat.astrbot_memory(self._body(1_500_000)))
            )
        except PermissionError:
            self._json(403, {"error": "这个 QQ 私聊入口未获授权。"})
        except (ValueError, TypeError):
            self._json(400, {"error": "记忆桥接请求无效。"})
        except KeyError:
            self._json(404, {"error": "找不到这个记忆操作。"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            LOG.exception("记忆桥接处理失败")
            self._json(500, {"error": "记忆桥接处理失败。"})

    def _pilot_owner(self):
        token = os.environ.get("PILOT_OWNER_TOKEN", "")
        if (
            len(token) < 16
            or self.headers.get("Sec-Fetch-Site") is not None
            or not hmac.compare_digest(
                self.headers.get("Authorization", "").encode("utf-8"),
                f"Bearer {token}".encode("utf-8"),
            )
        ):
            self._json(403, {"error": "主人操作未获授权。"})
            return
        try:
            payload = self._body(1_000_000)
            result = self.server.chat.pilot_owner(payload)
            LOG.info("[pilot_owner] action=%s session=%s result=%s",
                     payload.get("action"), payload.get("session_id"), result)
            self._json(200, result)
        except (ValueError, TypeError):
            self._json(400, {"error": "主人操作参数无效。"})
        except KeyError:
            self._json(404, {"error": "试点未启用。"})
        except Exception:
            LOG.exception("主人操作处理失败")
            self._json(500, {"error": "主人操作处理失败。"})

    def _route(self, method, url):
        app = self.server.chat
        params = {
            key: values[-1]
            for key, values in parse_qs(url.query, max_num_fields=20).items()
        }
        data = self._body() if method == "POST" else {}
        if method == "GET" and url.path == "/api/history":
            self._json(200, {"history": app.history(params.get("session"))})
        elif method == "POST" and url.path == "/api/chat":
            reply = self._run(app.chat(data.get("session"), data.get("text")))
            self._json(200, {"reply": reply})
        elif url.path.startswith(PAGE_API_PREFIX + "/"):
            self._json(200, self._run(app.dashboard(method, url.path, params, data)))
        else:
            raise KeyError(url.path)

    def _body(self, max_bytes=65536):
        if self.headers.get_content_type() != "application/json":
            raise ValueError("请求必须是 JSON。")
        length = int(self.headers.get("Content-Length", "0"))
        if length < 1 or length > max_bytes:
            raise ValueError("请求体大小超出允许范围。")
        try:
            data = json.loads(self.rfile.read(length))
        except (TimeoutError, ValueError):
            raise ValueError("请求体不是有效的 JSON。") from None
        if not isinstance(data, dict):
            raise TypeError("请求体须为对象。")
        return data

    def _run(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self.server.loop).result()

    def _json(self, status, data):
        self._send(
            status,
            "application/json; charset=utf-8",
            json.dumps(data, ensure_ascii=False).encode("utf-8"),
        )

    def _send(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'none'",
        )
        self.end_headers()
        self.wfile.write(body)


def _logs_to_stderr():
    """把已挂在 stdout 上的日志处理器改挂 stderr，保住启动横幅的地位。"""
    loggers = [logging.getLogger()]
    loggers += [
        obj for obj in logging.Logger.manager.loggerDict.values()
        if isinstance(obj, logging.Logger)
    ]
    for logger_obj in loggers:
        for handler in list(logger_obj.handlers):
            if isinstance(handler, logging.StreamHandler) and not isinstance(
                handler, logging.FileHandler
            ):
                stream = getattr(handler, "stream", None)
                if stream is not None and stream is not sys.stderr:
                    try:
                        handler.setStream(sys.stderr)
                    except Exception:
                        pass


async def _serve(args, settings):
    # stdout 只留给启动横幅：插件初始化日志都写 stderr，
    # 启动脚本解析首行时才不会被日志挤掉。
    banner_out = _BANNER_OUT
    _logs_to_stderr()
    try:  # loguru 的 sink 在导入时就绑定了原 stdout，必须重挂
        from loguru import logger as _loguru

        _loguru.remove()
        _loguru.add(sys.stderr)
    except Exception:
        pass
    chat = LocalChat(args.data_dir, settings)
    try:
        chat.start()
        with LocalHTTPServer(args.port, chat) as server:
            print(f"打开 {server.origin}/#{server.token}", file=banner_out, flush=True)
            try:
                await asyncio.to_thread(server.serve_forever)
            finally:
                await asyncio.to_thread(server.shutdown)
    finally:
        sys.stdout = banner_out
        await chat.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="本地 JSON 配置文件")
    parser.add_argument("--data-dir", default=Path(".cyrene-local"), type=Path)
    parser.add_argument("--port", default=8765, type=int)
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    os.umask(0o077)
    try:
        settings = (
            json.loads(args.config.read_text(encoding="utf-8")) if args.config else {}
        )
        if not isinstance(settings, dict):
            raise TypeError("配置须为 JSON 对象。")
        asyncio.run(_serve(args, settings))
    except KeyboardInterrupt:
        return
    except (OSError, KeyError, TypeError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"启动失败：{exc}\n")


if __name__ == "__main__":
    main()
