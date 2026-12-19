"""Cyrene Memory 官方插件页面 API（P0 加固版）。

安全模型（单用户个人插件）：
  1. 数据主体由配置 `page_api.owner_user_id` 决定，缺省 100000000；
  2. 所有查询强制按主体过滤，不再返回全库数据；
  3. 修改 / 删除 / 移动前先校验记录归属，不属于主体一律拒绝；
  4. 只读走 GET，任何写操作只走 POST（GET 修改已下线）；
  5. 统一走 storage._conn()，保留 WAL 与 busy_timeout，不再裸连 sqlite3；
  6. 跨表移动交给 storage.move_l0_atomic()，单事务完成。

改动记录：2026-12-01 P0 修复，见项目文档 15_AstrBot侧审查与修复台账_20261201.md
"""
from __future__ import annotations

import sqlite3
import time

PLUGIN_NAME = "astrbot_plugin_cyrene_memory"
PAGE_API_PREFIX = f"/{PLUGIN_NAME}/page"
OWNER_DEFAULT = "100000000"

_GET = ["GET"]
_POST = ["POST"]


def _deny(msg: str = "无权访问该记录") -> dict:
    return {"ok": False, "denied": True, "msg": msg}


def _astrbot_request():
    try:
        from quart import request
    except ImportError:
        from fastapi import request
    return request


class CyrenePageApi:
    def __init__(self, plugin, request_source=None) -> None:
        self.plugin = plugin
        self._request_source = request_source or _astrbot_request

    # ---------------- 路由 ----------------
    def register_routes(self) -> None:
        register = self.plugin.context.register_web_api
        # 查询类：只读，仅 GET
        register(f"{PAGE_API_PREFIX}/stats", self.get_stats, _GET, "Cyrene stats")
        register(f"{PAGE_API_PREFIX}/l0", self.get_l0, _GET, "Cyrene L0 list")
        register(f"{PAGE_API_PREFIX}/l1", self.get_l1, _GET, "Cyrene L1 list")
        register(f"{PAGE_API_PREFIX}/l2", self.get_l2, _GET, "Cyrene L2 list")
        register(f"{PAGE_API_PREFIX}/raw_logs", self.get_raw_logs, _GET, "Cyrene Raw Logs")
        register(f"{PAGE_API_PREFIX}/relationship", self.get_relationship, _GET, "Cyrene Rel")
        register(f"{PAGE_API_PREFIX}/tasks", self.get_tasks, _GET, "Cyrene Tasks")
        register(f"{PAGE_API_PREFIX}/archives", self.get_archives, _GET, "Cyrene Archives")
        # 修改类：仅 POST
        register(f"{PAGE_API_PREFIX}/l0_update", self.update_l0, _POST, "Update L0")
        register(f"{PAGE_API_PREFIX}/l0_simplify", self.simplify_l0, _POST, "Simplify L0")
        register(f"{PAGE_API_PREFIX}/l0_summarize", self.summarize_l0, _POST, "Summarize L0")
        register(f"{PAGE_API_PREFIX}/l0_move", self.move_l0, _POST, "Move L0")
        register(f"{PAGE_API_PREFIX}/l0_delete", self.del_l0, _POST, "Delete L0")
        register(f"{PAGE_API_PREFIX}/l1_delete", self.del_l1, _POST, "Delete L1")
        register(f"{PAGE_API_PREFIX}/l2_delete", self.del_l2, _POST, "Delete L2")

    # ---------------- 公共工具 ----------------
    def _owner(self) -> str:
        """当前数据主体。配置读不到时回落到内置默认值。"""
        try:
            cfg = self.plugin.config or {}
        except Exception:
            cfg = {}
        owner = None
        try:
            owner = (cfg.get("page_api") or {}).get("owner_user_id")
        except Exception:
            owner = None
        if not owner:
            owner = cfg.get("owner_user_id") if isinstance(cfg, dict) else None
        return str(owner or OWNER_DEFAULT)

    def _conn(self):
        return self.plugin.storage._conn()

    def _owned_row(self, conn, table: str, rid):
        """按 id 取记录并校验归属。table 只接受内部常量。"""
        if rid in (None, "", 0):
            return None
        try:
            row = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (rid,)).fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        keys = row.keys()
        if "user_id" not in keys:
            return None
        return row if str(row["user_id"]) == self._owner() else None

    async def _extract_data(self):
        """兼容 POST JSON 与查询串，绝不落空。"""
        try:
            request = self._request_source()
            if request.method == "POST":
                for getter in ("get_json", "json"):
                    try:
                        data = getattr(request, getter)
                        data = data() if callable(data) else data
                        if hasattr(data, "__await__"):
                            data = await data
                        if data:
                            return data
                    except Exception:
                        continue
            if request.args:
                return dict(request.args)
        except Exception:
            pass
        return {}

    # ---------------- 查询类 ----------------
    async def get_stats(self):
        owner = self._owner()
        conn = self._conn()
        try:
            def count(sql: str) -> int:
                return conn.execute(sql, (owner,)).fetchone()[0]

            return {
                "l0": count("SELECT COUNT(*) FROM l0_profile WHERE user_id = ?"),
                "l1": count("SELECT COUNT(*) FROM l1_working WHERE user_id = ?"),
                "l2": count("SELECT COUNT(*) FROM l2_events WHERE user_id = ?"),
                "rel": count("SELECT COUNT(*) FROM relationship_state WHERE user_id = ?"),
                "tasks": count("SELECT COUNT(*) FROM tasks WHERE user_id = ? AND status != 'done'"),
                "raw": count("SELECT COUNT(*) FROM raw_logs WHERE user_id = ?"),
            }
        finally:
            conn.close()

    async def get_l0(self):
        return {"items": self.plugin.storage.get_l0(self._owner())}

    async def get_l1(self):
        return {"items": self.plugin.storage.get_l1_working(self._owner())}

    async def get_l2(self):
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT id, user_id, content, sentiment, tags, importance, created_at, emotion_note "
                "FROM l2_events WHERE user_id = ? ORDER BY created_at DESC LIMIT 200",
                (self._owner(),),
            ).fetchall()
            return {"items": [dict(r) for r in rows]}
        finally:
            conn.close()

    async def get_raw_logs(self):
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT id, user_id, role, substr(content,1,200) AS preview, created_at "
                "FROM raw_logs WHERE user_id = ? ORDER BY created_at DESC LIMIT 200",
                (self._owner(),),
            ).fetchall()
            return {"items": [dict(r) for r in rows]}
        finally:
            conn.close()

    async def get_relationship(self):
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT * FROM relationship_state WHERE user_id = ? ORDER BY updated_at DESC",
                (self._owner(),),
            ).fetchall()
            return {"items": [dict(r) for r in rows]}
        finally:
            conn.close()

    async def get_tasks(self):
        return {"items": self.plugin.storage.get_all_tasks(self._owner())}

    async def get_archives(self):
        return {"items": self.plugin.storage.get_archives()}

    # ---------------- 修改类（仅 POST） ----------------
    async def update_l0(self):
        data = await self._extract_data()
        rid, val = data.get("id"), data.get("value")
        if not rid or val is None:
            return {"ok": False, "msg": "缺少参数"}
        conn = self._conn()
        try:
            if not self._owned_row(conn, "l0_profile", rid):
                return _deny()
            conn.execute(
                "UPDATE l0_profile SET value = ?, updated_at = ? WHERE id = ? AND user_id = ?",
                (val, time.time(), rid, self._owner()),
            )
            conn.commit()
            return {"ok": True, "value": val}
        finally:
            conn.close()

    async def simplify_l0(self):
        data = await self._extract_data()
        rid, text = data.get("id"), data.get("value")
        if not rid or text is None:
            return {"ok": False, "msg": "缺少参数"}
        conn = self._conn()
        try:
            if not self._owned_row(conn, "l0_profile", rid):
                return _deny()
        finally:
            conn.close()
        prompt = "请将以下内容精简到30字以内，保留核心事实：" + chr(10) + chr(10) + text
        new_val = await self.plugin._get_llm_response(prompt)
        conn = self._conn()
        try:
            conn.execute(
                "UPDATE l0_profile SET value = ?, updated_at = ? WHERE id = ? AND user_id = ?",
                (new_val, time.time(), rid, self._owner()),
            )
            conn.commit()
            return {"ok": True, "value": new_val}
        finally:
            conn.close()

    async def summarize_l0(self):
        data = await self._extract_data()
        rid = data.get("id")
        key, old_val = data.get("key"), data.get("value")
        if not rid or not key:
            return {"ok": False, "msg": "缺少参数"}
        owner = self._owner()
        conn = self._conn()
        try:
            if not self._owned_row(conn, "l0_profile", rid):
                return _deny()
            l2_rows = conn.execute(
                "SELECT content FROM l2_events WHERE user_id = ? AND content LIKE ? "
                "ORDER BY created_at DESC LIMIT 5",
                (owner, "%" + key + "%"),
            ).fetchall()
            l1_rows = conn.execute(
                "SELECT role, content FROM raw_logs WHERE user_id = ? AND content LIKE ? "
                "ORDER BY created_at DESC LIMIT 10",
                (owner, "%" + key + "%"),
            ).fetchall()
        finally:
            conn.close()
        archive_hits = self.plugin.storage.search_archives(key, limit=10)
        nl = chr(10)
        context = "【L2】" + nl + nl.join([r["content"] for r in l2_rows]) + nl
        context += "【L1】" + nl + nl.join([r["role"] + ": " + r["content"] for r in l1_rows]) + nl
        context += "【归档】" + nl + nl.join(archive_hits)
        prompt = (
            "重新总结键名 '" + key + "'。旧值：" + (old_val or "") + nl + "上下文：" + nl
            + context + nl + nl + "直接输出更新后的值："
        )
        new_val = await self.plugin._get_llm_response(prompt)
        conn = self._conn()
        try:
            conn.execute(
                "UPDATE l0_profile SET value = ?, updated_at = ? WHERE id = ? AND user_id = ?",
                (new_val, time.time(), rid, owner),
            )
            conn.commit()
            return {"ok": True, "value": new_val}
        finally:
            conn.close()

    async def move_l0(self):
        data = await self._extract_data()
        rid, target = data.get("id"), data.get("target")
        if not rid or target not in ("l1", "l2"):
            return {"ok": False, "msg": "参数错误"}
        try:
            moved = self.plugin.storage.move_l0_atomic(int(rid), target, self._owner())
        except ValueError:
            return {"ok": False, "msg": "参数错误"}
        except Exception as e:
            return {"ok": False, "msg": str(e)}
        if not moved:
            return _deny("记录不存在或不属于当前主体")
        return {"ok": True}

    async def del_l0(self):
        return await self._delete("l0_profile")

    async def del_l1(self):
        return await self._delete("l1_working")

    async def del_l2(self):
        return await self._delete("l2_events")

    async def _delete(self, table: str) -> dict:
        data = await self._extract_data()
        rid = data.get("id")
        if not rid:
            return {"ok": False, "msg": "缺少参数"}
        conn = self._conn()
        try:
            if not self._owned_row(conn, table, rid):
                return _deny()
            conn.execute(
                f"DELETE FROM {table} WHERE id = ? AND user_id = ?", (rid, self._owner())
            )
            conn.commit()
            return {"ok": True, "deleted": rid}
        finally:
            conn.close()
