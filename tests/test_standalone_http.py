"""Exercise the local entry in its own process with no AstrBot dependencies."""

import json
import os
import re
import select
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

ROOT = Path(__file__).resolve().parents[1]
SESSION_A = "a" * 32
SESSION_B = "b" * 32
PAGE = "/astrbot_plugin_cyrene_memory/page"
OLD_MEMORY = "基线旧记忆：静海样机"
NEW_MEMORY = "工作台当前名称：白榆"
COMMITMENT = "我计划周六核对志愿时长证明"


@pytest.fixture
def model(tmp_path):
    received = []
    model_wait = Event()
    model_resume = Event()

    class TestModel(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.path, body))
            last = body["messages"][-1]
            if last.get("content", "").endswith("暂缓这一轮"):
                model_wait.set()
                model_resume.wait(timeout=12)
            if last["role"] == "tool":
                result = {"content": "项目进度已记录"}
            elif last["content"].endswith(("请更新工作台计划", "把工作台改到周五")):
                summary = (
                    "测试改为周五"
                    if last["content"].endswith("周五")
                    else "测试改为周四"
                )
                result = {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call-test",
                            "type": "function",
                            "function": {
                                "name": "cyrene_update_task",
                                "arguments": json.dumps(
                                    {
                                        "title": "工作台",
                                        "summary": summary,
                                        "status": "active",
                                    }
                                ),
                            },
                        }
                    ],
                }
            else:
                prompt = last["content"]
                result = {
                    "content": "；".join(
                        item
                        for item in (
                            OLD_MEMORY,
                            NEW_MEMORY,
                            "测试改为周四",
                            "测试改为周五",
                        )
                        if item in prompt
                    )
                    or "收到"
                }
            data = json.dumps({"choices": [{"message": result}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), TestModel) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        config = tmp_path / "settings.json"
        config.write_text(
            json.dumps(
                {
                    "owner_user_id": "fixture-owner",
                    "models": {
                        "default": {
                            "model": "fixture-model",
                            "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        try:
            yield config, received, model_wait, model_resume
        finally:
            model_resume.set()
            server.shutdown()
            worker.join()


class LocalClient:
    def __init__(self, launch_url):
        self.origin, self.token = launch_url.split("/#")

    def request(self, path, body=None, *, token=None, origin=None):
        headers = {
            "Authorization": f"Bearer {self.token if token is None else token}",
            "Sec-Fetch-Site": "same-origin",
            "Content-Type": "application/json",
        }
        if origin is not None:
            headers["Origin"] = origin
        request = Request(
            self.origin + path,
            headers=headers,
            data=json.dumps(body).encode() if body is not None else None,
        )
        with urlopen(request, timeout=10) as response:
            data = response.read()
            return (
                json.loads(data)
                if response.headers.get_content_type() == "application/json"
                else data
            )

    def chat(self, session, text, **kwargs):
        return self.request("/api/chat", {"session": session, "text": text, **kwargs})[
            "reply"
        ]


@contextmanager
def run_local(data_dir, config):
    args = [
        sys.executable,
        str(ROOT / "standalone.py"),
        "--port",
        "0",
        "--data-dir",
        str(data_dir),
        "--config",
        str(config),
    ]
    env = os.environ.copy()
    # Keep PYTHONPATH when the caller supplies one: the Core wheel used for
    # local testing (cyrene_mind) lives outside site-packages, and the child
    # process must see the same environment as the parent.
    with subprocess.Popen(
        args,
        cwd=data_dir.parent,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as proc:
        try:
            assert proc.stdout is not None
            assert select.select([proc.stdout], [], [], 15)[0], "本地程序未启动"
            line = proc.stdout.readline()
            assert line.startswith("打开 http://127.0.0.1:"), (
                proc.stderr.read() if proc.poll() is not None and proc.stderr else line
            )
            yield LocalClient(line.strip().split(" ", 1)[1])
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT)
            try:
                proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                raise
        assert proc.returncode == 0


def test_independent_chat_memory_and_project_survive_restart(tmp_path, model):
    config, model_calls, _, _ = model
    data_dir = tmp_path / "local"
    previous_db = data_dir / "cyrene_memory.db"
    # Create an existing-format DB through the same storage class the plugin uses.
    subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from storage import CyreneStorage; import sys; "
                "s = CyreneStorage(sys.argv[1]); "
                "s.upsert_l0('fixture-owner', 'preference', '原有样机', sys.argv[2]); "
                "s.upsert_l0('someone-else', 'preference', '另一个账号', 'PRIVATE-OTHER')"
            ),
            str(previous_db),
            OLD_MEMORY,
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )

    with run_local(data_dir, config) as local:
        assert b"Cyrene Memory" in local.request("/")
        assert b"/local-dashboard.js" in local.request("/dashboard")
        assert "已写入 L0" in local.chat(
            SESSION_A, f"/cyrene_remember preference|工作台|{NEW_MEMORY}"
        )
        assert OLD_MEMORY in local.chat(SESSION_A, "之前的样机叫什么？")
        assert "PRIVATE-OTHER" not in model_calls[-1][1]["messages"][-1]["content"]

        reply = local.chat(SESSION_A, f"/cyrene_commit {COMMITMENT}")
        ticket = re.search(r"cand-[a-f0-9]+", reply)
        assert ticket is not None, reply
        candidate = ticket.group()
        assert "没有找到" in local.chat(SESSION_A, "/cyrene_commitments 志愿")
        assert "已确认承诺" in local.chat(SESSION_A, f"/cyrene_confirm {candidate}")

        assert "项目进度已记录" == local.chat(SESSION_A, "请更新工作台计划")
        assert model_calls[-2][0] == "/v1/chat/completions"
        assert "cyrene_update_task" in {
            t["function"]["name"] for t in model_calls[-2][1]["tools"]
        }
        assert "已更新任务" in model_calls[-1][1]["messages"][-1]["content"]

        assert local.request(f"/api/history?session={SESSION_B}") == {"history": []}
        reply = local.chat(SESSION_B, "工作台有什么进度？")
        assert NEW_MEMORY in reply and "测试改为周四" in reply
        assert local.chat(SESSION_B, "把工作台改到周五") == "项目进度已记录"
        pending = re.search(
            r"cand-[a-f0-9]+",
            local.chat(SESSION_A, "/cyrene_commit 我计划周一检查另一台样机"),
        ).group()

    with run_local(data_dir, config) as local:
        assert "未知候选" in local.chat(SESSION_A, f"/cyrene_confirm {pending}")
        confirmed = local.chat(SESSION_B, "/cyrene_commitments 志愿")
        assert COMMITMENT in confirmed and f"出处 {SESSION_A}#" in confirmed
        assert "测试改为周五" in local.chat(SESSION_B, "工作台当前进度是什么？")
        tasks = local.request(f"{PAGE}/tasks")["items"]
        matching_tasks = [item for item in tasks if item["title"] == "工作台"]
        assert [item["summary"] for item in matching_tasks] == ["测试改为周五"]
        history = local.request(f"/api/history?session={SESSION_A}")["history"]
        assert history[-1]["content"] == "项目进度已记录"

        profile = local.request(f"{PAGE}/l0")["items"]
        assert len(profile) == 2 and all(
            row["user_id"] == "fixture-owner" for row in profile
        )
        row = next(row for row in profile if row["key"] == "工作台")
        assert local.request(f"{PAGE}/l0_update", {"id": row["id"], "value": "木棉"})[
            "ok"
        ]
        assert "木棉" in local.chat(
            SESSION_A, "/cyrene_profile", user_id="someone-else"
        )
        assert "PRIVATE-OTHER" not in local.chat(
            SESSION_A, "/cyrene_profile", user_id="someone-else"
        )


def test_http_access_stays_local_and_needs_launch_token(tmp_path, model):
    config, _, _, _ = model
    with run_local(tmp_path / "local", config) as local:
        for headers in ({"token": ""}, {"origin": "https://example.test"}):
            with pytest.raises(HTTPError) as error:
                local.request(f"{PAGE}/stats", **headers)
            assert error.value.code == 403
        with pytest.raises(HTTPError) as error:
            local.request(
                "/api/chat",
                {"session": SESSION_A, "text": "/help"},
                origin="https://example.test",
            )
        assert error.value.code == 403
        reply = local.chat(SESSION_A, "/cyrene_l0_clear")
        assert "确认" in reply


_BRIDGE_TOKEN = "fixtureonly0123456789abcdefghijklmnop"
_QQ_PLATFORM = "qq-private-test"

_QQ_CLIENT = """
import asyncio
import json
import os
import sys
from importlib import import_module

root, origin, mode, expected, candidate = sys.argv[1:]
sys.path.insert(0, root)
package = import_module("standalone").__package__
memory = import_module(package + ".main")
host = import_module(package + ".standalone_host")

class GroupEvent(host.AstrMessageEvent):
    def get_message_type(self):
        return "GroupMessage"

async def run():
    plugin = memory.CyreneMemoryPlugin(host.Context(), {
        "remote_memory": {
            "enabled": True, "endpoint": origin, "platform_id": "qq-private-test",
            "sender_id": "fixture-owner",
        }
    })
    # Initialize the real plugin in remote mode with no local storage.
    assert not hasattr(plugin, "storage")
    assert not hasattr(plugin, "embedder")
    def event(text, type_=host.AstrMessageEvent, actor="fixture-owner"):
        return type_(text, actor, "q-session", namespace="qq-private-test")
    async def command(handler, text, **kwargs):
        return "\\n".join([part async for part in handler(event(text, **kwargs))])
    async def prepare(text):
        message = event(text)
        request = host.ProviderRequest("existing AstrBot prompt")
        await plugin.on_llm_request(message, request)
        return message, request.prompt
    try:
        if mode == "write":
            profile = [part async for part in plugin.cyrene_update_profile(
                event("保存画像"), "preference", "称呼", "白榆"
            )]
            assert any("已记录 L0" in part for part in profile), profile
            working = [part async for part in plugin.cyrene_update_working_memory(
                event("保存工作记忆"), "样机编号", "青石四号"
            )]
            assert any("已更新工作记忆" in part for part in working), working
            search = [part async for part in plugin.cyrene_search(
                event("查询样机编号"), "样机编号", scope="l1"
            )]
            assert any("青石四号" in part for part in search), search
            result = [part async for part in plugin.cyrene_update_task(
                event("工作台项目"), "工作台", "测试改为周四"
            )]
            assert "已更新任务" in result[0], result
            message, prompt = await prepare("目前工作台进展")
            assert "测试改为周四" in prompt and prompt.endswith("existing AstrBot prompt")
            await plugin.on_llm_response(message, host.LLMResponse("QQ 收到进度"))
            response = await command(plugin.cyrene_commit, "/cyrene_commit 我计划周六复核清单")
            print(json.dumps({"candidate_reply": response}))
        elif mode == "confirm":
            confirmation = await command(plugin.cyrene_confirm, "/cyrene_confirm " + candidate)
            assert "已确认承诺" in confirmation, confirmation
        elif mode == "read":
            _, prompt = await prepare("工作台现在什么进展")
            assert expected in prompt, prompt
            assert "测试改为周四" not in prompt
            hits = await command(plugin.cyrene_commitments, "/cyrene_commitments 清单")
            assert "我计划周六复核清单" in hits and "出处 q-session#" in hits, hits
        elif mode == "deny":
            for kwargs in ({"type_": GroupEvent}, {"actor": "unbound-account"}):
                reply = await command(plugin.cyrene_remember, "/cyrene_remember preference|test|leak", **kwargs)
                assert "没有授权" in reply, reply
                request = host.ProviderRequest("existing AstrBot prompt")
                await plugin.on_llm_request(event("test", **kwargs), request)
                assert request.prompt == "existing AstrBot prompt"
        else:
            _, prompt = await prepare("工作台项目")
            assert prompt == "existing AstrBot prompt"
            reply = await command(plugin.cyrene_profile, "/cyrene_profile")
            assert "暂时不可用" in reply, reply
    finally:
        await plugin.terminate()
    assert not os.path.exists(os.environ["CYRENE_DB"])

asyncio.run(run())
"""


def _run_qq_client(origin, mode, local_db, *, expected="", candidate=""):
    env = dict(os.environ, CYRENE_DB=str(local_db))
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            _QQ_CLIENT,
            str(ROOT),
            origin,
            mode,
            expected,
            candidate,
        ],
        cwd=ROOT.parent,
        env=env,
        text=True,
        capture_output=True,
        timeout=25,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_astrbot_remote_plugin_and_browser_share_one_store(
    tmp_path, model, monkeypatch
):
    config, model_calls, model_wait, model_resume = model
    monkeypatch.setenv("CYRENE_ASTRBOT_BRIDGE_TOKEN", _BRIDGE_TOKEN)
    settings = json.loads(config.read_text())
    settings["astrbot_bridge"] = {
        "enabled": True,
        "platform_id": _QQ_PLATFORM,
        "sender_id": "fixture-owner",
    }
    config.write_text(json.dumps(settings))
    data_dir = tmp_path / "shared-memory"
    local_db = tmp_path / "astrbot-must-not-write.db"

    with run_local(data_dir, config) as local:
        result = _run_qq_client(local.origin, "write", local_db)
        candidate = re.search(
            r"cand-[a-f0-9]+", json.loads(result)["candidate_reply"]
        ).group()
        assert (
            model_calls == []
        )  # AstrBot's ordinary reply is produced on its own side.
        assert "没有找到" in local.chat(SESSION_B, "/cyrene_commitments 清单")
        assert "其他" in local.chat(SESSION_B, f"/cyrene_confirm {candidate}")
        _run_qq_client(local.origin, "confirm", local_db, candidate=candidate)
        assert "出处 q-session#" in local.chat(SESSION_B, "/cyrene_commitments 清单")
        assert "测试改为周四" in local.chat(SESSION_B, "工作台当前进度")
        assert local.chat(SESSION_B, "把工作台改到周五") == "项目进度已记录"
        _run_qq_client(local.origin, "deny", local_db)
        profile = local.request(f"{PAGE}/l0")["items"]
        assert [(row["key"], row["value"]) for row in profile] == [("称呼", "白榆")]

        bridge = "/api/v1/astrbot/memory"
        payload = {
            "action": "prepare",
            "platform_id": _QQ_PLATFORM,
            "sender_id": "fixture-owner",
            "session_id": "q-session",
        }
        with pytest.raises(HTTPError) as error:
            local.request(bridge, payload, token=_BRIDGE_TOKEN)
        assert (
            error.value.code == 403
        )  # Browser headers cannot use the bridge credential.
        for token, sender in (
            (local.token, "fixture-owner"),
            (_BRIDGE_TOKEN, "unknown"),
        ):
            request = Request(
                local.origin + bridge,
                data=json.dumps({**payload, "sender_id": sender}).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {token}",
                },
            )
            with pytest.raises(HTTPError) as error:
                urlopen(request, timeout=5)
            assert error.value.code == 403

    _run_qq_client(local.origin, "offline", local_db)
    with (
        run_local(data_dir, config) as restarted,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        web_reply = pool.submit(restarted.chat, SESSION_B, "暂缓这一轮")
        try:
            assert model_wait.wait(timeout=5)
            _run_qq_client(restarted.origin, "read", local_db, expected="测试改为周五")
        finally:
            model_resume.set()
        assert web_reply.result(timeout=5)


def test_bridged_record_event_accepts_numeric_importance(tmp_path, monkeypatch):
    monkeypatch.setenv("CYRENE_ASTRBOT_BRIDGE_TOKEN", _BRIDGE_TOKEN)
    config = tmp_path / "settings.json"
    config.write_text(
        json.dumps(
            {
                "owner_user_id": "fixture-owner",
                "astrbot_bridge": {
                    "enabled": True,
                    "platform_id": _QQ_PLATFORM,
                    "sender_id": "fixture-owner",
                },
            }
        )
    )
    with run_local(tmp_path / "local", config) as local:

        def record(content, **fields):
            request = Request(
                local.origin + "/api/v1/astrbot/memory",
                data=json.dumps(
                    {
                        "action": "tool",
                        "name": "cyrene_record_event",
                        "platform_id": _QQ_PLATFORM,
                        "sender_id": "fixture-owner",
                        "session_id": "long-term-event-test",
                        "arguments": {"content": content, **fields},
                    }
                ).encode(),
                headers={
                    "Authorization": f"Bearer {_BRIDGE_TOKEN}",
                    "Content-Type": "application/json",
                },
            )
            with urlopen(request, timeout=5) as response:
                return json.load(response)["reply"]

        assert "已记录 L2" in record("数字重要度", importance=0.8)
        assert "已记录 L2" in record("旧调用的字符串", importance="0.65")
        assert "已记录 L2" in record("零重要度", importance=0)
        assert "已记录 L2" in record("默认重要度")
        assert "参数无效" in record("错误的数字", importance="高")
        assert "参数无效" in record("非有限数", importance="nan")
        assert "参数无效" in record("布尔值", importance=True)

        saved = {
            item["content"]: item["importance"]
            for item in local.request(f"{PAGE}/l2")["items"]
        }
        assert saved == {
            "数字重要度": 0.8,
            "旧调用的字符串": 0.65,
            "零重要度": 0,
            "默认重要度": 0.5,
        }


def test_project_handoff_is_recalled_by_short_question_after_restart(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("CYRENE_ASTRBOT_BRIDGE_TOKEN", _BRIDGE_TOKEN)
    config = tmp_path / "settings.json"
    config.write_text(
        json.dumps(
            {
                "owner_user_id": "fixture-owner",
                "astrbot_bridge": {
                    "enabled": True,
                    "platform_id": _QQ_PLATFORM,
                    "platform_ids": [_QQ_PLATFORM, "webchat"],
                    "sender_id": "fixture-owner",
                },
            }
        )
    )

    def bridge(local, platform, session, action, **fields):
        request = Request(
            local.origin + "/api/v1/astrbot/memory",
            data=json.dumps(
                {
                    "platform_id": platform,
                    "sender_id": "fixture-owner",
                    "session_id": session,
                    "action": action,
                    **fields,
                }
            ).encode(),
            headers={
                "Authorization": f"Bearer {_BRIDGE_TOKEN}",
                "Content-Type": "application/json",
            },
        )
        with urlopen(request, timeout=5) as response:
            return json.load(response)

    def save(local, title, summary, *, status="active"):
        reply = bridge(
            local,
            "webchat",
            "project-window",
            "tool",
            name="cyrene_update_task",
            arguments={
                "title": title,
                "summary": summary,
                "status": status,
            },
        )
        assert "已更新任务" in reply["reply"]

    def search(local, query, scope="all"):
        return bridge(
            local,
            _QQ_PLATFORM,
            "main-window",
            "tool",
            name="cyrene_search",
            arguments={"query": query, "scope": scope},
        )["reply"]

    data_dir = tmp_path / "local"
    with run_local(data_dir, config) as local:
        save(local, "C 语言复习", "下一步：先刷选择题。")
        save(
            local,
            "C 语言复习",
            "下一步：字符串库函数。1/5 笔试，1/6 实验。资料：作业/CPP备考/备考计划.md。",
        )
        old = bridge(
            local,
            "webchat",
            "project-window",
            "tool",
            name="cyrene_update_working_memory",
            arguments={"key": "C 复习", "value": "旧安排：先刷选择题。"},
        )
        assert "已更新" in old["reply"]
        save(local, "C++ 复习", "下一步：模板和迭代器。")
        save(local, "英语复习", "下一步：练习完形填空。", status="done")
        save(local, "服务器运维", "下一步：检查磁盘。")
        save(local, "图像整理", "下一步：归档素材。")
        assert "字符串库函数" in search(local, "明天 C 复习下一步")

    with run_local(data_dir, config) as local:
        c_search = search(local, "明天 C 复习下一步", "tasks")
        assert "字符串库函数" in c_search and "作业/CPP备考/备考计划.md" in c_search
        assert "先刷选择题" not in c_search
        assert "模板和迭代器" not in c_search and "完形填空" not in c_search
        assert "模板和迭代器" in search(local, "C++ 复习做到哪了", "tasks")
        assert "完形填空" in search(local, "英语复习进度", "tasks")
        assert "字符串库函数" in search(local, "下次 C语言复习先做什么", "tasks")
        assert "字符串库函数" in search(local, "Ｃ复习进度", "tasks")
        assert "先刷选择题" not in search(local, "明天 C 复习下一步")
        assert "先刷选择题" not in search(local, "C 复习 下一步")
        assert "先刷选择题" in search(local, "C 复习", "l1")
        for query, expected in (
            ("明天 C 复习下一步 1/5", "1/5 笔试"),
            ("C语言复习的实验是哪天", "1/6 实验"),
            ("那份备考计划在哪", "作业/CPP备考/备考计划.md"),
            ("备考计划.md 放哪了", "作业/CPP备考/备考计划.md"),
            ("帮我找备考计划.md在哪", "作业/CPP备考/备考计划.md"),
            ("作业/CPP备考/备考计划.md 在哪", "作业/CPP备考/备考计划.md"),
            ("服务器", "检查磁盘"),
        ):
            assert expected in search(local, query, "tasks"), query
        assert "没有找到" in search(local, "备考计划.md.bak 放哪了", "tasks")
        assert "没有找到" in search(local, "别的目录/备考计划.md 放哪了", "tasks")
        assert "没有找到" in search(local, "明天 Python 复习下一步", "tasks")
        assert "没有找到" in search(local, "C# 复习下一步", "tasks")
        assert "没有找到" in search(local, "今天复习下一步", "tasks")
        prefix = bridge(
            local,
            _QQ_PLATFORM,
            "main-window",
            "prepare",
            text="明天 C 复习下一步",
        )["prefix"]
        assert "字符串库函数" in prefix and "模板和迭代器" not in prefix


def test_message_starting_with_absolute_path_is_not_treated_as_command(tmp_path, model):
    """真机复验发现：以 / 开头的问句被当命令，回「命令不存在」。"""
    config, _, _, _ = model
    path_question = "/tmp/cyrene-fixture/jobs/course/requirements.md 在哪？"
    with run_local(tmp_path / "local", config) as local:
        assert local.chat(SESSION_A, "/help").startswith("可用命令")
        reply = local.chat(SESSION_B, path_question)
        assert "命令不存在" not in reply
        assert reply == "收到"
