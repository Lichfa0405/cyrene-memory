import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
sys.path.insert(0, str(HERE))
from adapter import AdapterConfig, EverOSAdapter, SourceMap, classify_query  # noqa: E402


class RoutingTests(unittest.TestCase):
    def test_classification(self):
        # Default (keyword routing OFF, Issue #16): only the ambiguous-write
        # gate and explicit experience keywords fire; ordinary keyword text
        # such as 要求/进度/历史 no longer routes anywhere.
        self.assertEqual(classify_query("课程要求是什么？"), "none")
        self.assertEqual(classify_query("课程现在做到哪？"), "none")
        self.assertEqual(classify_query("以前旧统计表怎么写的？"), "none")
        self.assertEqual(classify_query("上次那个类似的情况后来怎么着来着？"), "experience")
        # R1 rework: technical/material words never route to experience.
        self.assertEqual(classify_query("检查项目中重复的依赖，并计算安装包 SHA256"), "none")
        self.assertEqual(classify_query("示例案例照片怎么处理？"), "none")
        self.assertEqual(classify_query("帮我把示例任务进度更新一下"), "ambiguous_update")
        self.assertEqual(classify_query("今天有点累，想吃点热的"), "none")

    def test_classification_with_keyword_routing_enabled(self):
        self.assertEqual(
            classify_query("课程要求是什么？", keyword_routing=True),
            "course_requirement",
        )
        self.assertEqual(
            classify_query("课程现在做到哪？", keyword_routing=True),
            "current_progress",
        )
        self.assertEqual(
            classify_query("以前旧统计表怎么写的？", keyword_routing=True),
            "historical_stats",
        )
        self.assertEqual(
            classify_query("今天有点累，想吃点热的", keyword_routing=True), "none"
        )
        # R1 rework: even with keyword routing ON, technical words stay "none".
        self.assertEqual(
            classify_query("检查项目中重复的依赖，并计算安装包 SHA256", keyword_routing=True),
            "none",
        )

    def test_default_off_and_session_allowlist(self):
        cfg = AdapterConfig(enabled=False)
        self.assertFalse(EverOSAdapter(cfg).should_handle("everos-test-a"))
        cfg.enabled = True
        with tempfile.TemporaryDirectory() as tmp:
            adapter = EverOSAdapter(cfg, source_map=SourceMap(Path(tmp) / "map.json"))
            self.assertTrue(adapter.should_handle("everos-test-a"))
            self.assertFalse(adapter.should_handle("prod-chat-001"))
            result = adapter.answer_context("prod-chat-001", "课程要求是什么？")
            self.assertFalse(result["enabled"])
            self.assertEqual(result["everos_calls"], 0)

    def test_exact_session_binding_overrides_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AdapterConfig(
                enabled=True,
                allowed_prefixes=("session-",),
                session_routes={"session-exact": ["course_requirement"]},
            )
            adapter = EverOSAdapter(cfg, source_map=SourceMap(Path(tmp) / "map.json"))
            self.assertTrue(adapter.should_handle("session-exact"))
            self.assertFalse(adapter.should_handle("session-other"))


if __name__ == "__main__":
    unittest.main()
