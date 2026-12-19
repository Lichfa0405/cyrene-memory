#!/usr/bin/env python3
"""任务写回保护 · 离线复现脚本（不含任何令牌与真实账号）

默认行为：纯离线，导入同目录下的 storage.py，用固定样例文本验证三点：
    1. 分段文本能被识别（has_sections）
    2. 无标签写回会被合并逻辑保留原段落，而不是整段覆盖
    3. 无分段历史（老自由文本任务）仍可整体编辑

不连数据库、不连服务、不读配置，跑完不留痕。

可选：--bridge http://127.0.0.1:PORT 时，改用桥接接口验证线上行为。
此时需要环境变量 CYRENE_ASTRBOT_BRIDGE_TOKEN（服务侧同一把令牌），
以及 --user / --platform 两个参数（被授权的账号与平台实例）。
该模式会真的写对方服务的库，请只对临时库起的服务使用。

用法：
    python3 probe_task_writeback.py
    python3 probe_task_writeback.py --bridge http://127.0.0.1:8766 --user 10000 --platform 001
退出码：0 全部符合预期；1 有不符合预期的项。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

FIXTURE = (
    "要求：听力两套 + 写作一篇（约 150 词）；"
    "资料：作业要求.md；"
    "进度：听力第一套未做；"
    "下一步：打开资料确认要求"
)
UNLABELED = "听力第一套已完成"
LABELED = "进度：听力第一套已完成"


def _load_storage():
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, here)
    sys.path.insert(0, os.path.dirname(here))  # 仓库根目录：storage.py 所在
    import storage  # noqa: PLC0415

    return storage


def offline() -> int:
    st = _load_storage()
    fails = 0

    def check(name, ok, detail=""):
        nonlocal fails
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
        if not ok:
            fails += 1

    check("分段文本可识别", st.has_sections(FIXTURE))
    check("无标签文本不含分段", not st.has_sections(UNLABELED))

    merged = st.merge_summary(FIXTURE, UNLABELED)
    check("原有段落全部保留", all(k in merged for k in ("要求", "资料", "下一步")))
    check("未提交段落原文未被冲掉", "听力两套" in merged and "作业要求.md" in merged)

    merged2 = st.merge_summary(FIXTURE, LABELED)
    check("带标签写回只改对应段", "进度：听力第一套已完成" in merged2 and "听力两套" in merged2)

    legacy = st.merge_summary("随手记：先做听力", "先做听力，明天再写作")
    check("无分段历史的自由文本仍可整体编辑", "明天再写作" in legacy, legacy)

    print("\n结论：" + ("全部符合预期" if fails == 0 else f"{fails} 项不符合预期"))
    return 0 if fails == 0 else 1


def bridge(url: str, user: str, platform: str, title: str) -> int:
    token = os.environ.get("CYRENE_ASTRBOT_BRIDGE_TOKEN", "")
    if len(token) < 32:
        print("缺少 CYRENE_ASTRBOT_BRIDGE_TOKEN，取消桥接验证。", file=sys.stderr)
        return 1

    def call(summary: str):
        payload = {
            "platform_id": platform,
            "sender_id": user,
            "session_id": "probe",
            "action": "tool",
            "name": "cyrene_update_task",
            "arguments": json.dumps(
                {"title": title, "status": "active", "summary": summary},
                ensure_ascii=False,
            ),
        }
        req = urllib.request.Request(
            url.rstrip("/") + "/api/v1/astrbot/memory",
            data=json.dumps(payload).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + token,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read()).get("reply", "")
        except urllib.error.HTTPError as exc:
            return f"HTTP {exc.code}: {exc.read().decode()[:200]}"

    print("① 无标签写回 →", call(UNLABELED))
    print("② 带标签写回 →", call(LABELED))
    print(f"\n请自行核对标题「{title}」的记录：第①次应未写入，第②次只改「进度」段。")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="任务写回保护复现脚本")
    ap.add_argument("--bridge", help="桥接地址，如 http://127.0.0.1:8766；不给则纯离线")
    ap.add_argument("--user", default="", help="被授权的账号 ID（仅桥接模式需要）")
    ap.add_argument("--platform", default="", help="平台实例 ID（仅桥接模式需要）")
    ap.add_argument("--title", default="【probe】临时任务", help="桥接模式使用的任务标题")
    args = ap.parse_args()

    if args.bridge:
        if not (args.user and args.platform):
            print("桥接模式需同时给 --user 与 --platform。", file=sys.stderr)
            return 1
        return bridge(args.bridge, args.user, args.platform, args.title)
    return offline()


if __name__ == "__main__":
    raise SystemExit(main())
