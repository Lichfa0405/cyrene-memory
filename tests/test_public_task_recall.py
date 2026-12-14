"""合成的任务标题与路径；只用临时 SQLite，既不启动 AstrBot 也不请求模型。"""

import asyncio
import os
import struct
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE / "acceptance"))

import stage3_acceptance as base

from extractor import extract
from recall import recall
from storage import CyreneStorage

TITLE = "归档任务进度"
PATH = "/srv/orchid/task_index.md"


class PublicTaskRecallTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = str(Path(tmp.name) / "test.db")
        self.store = CyreneStorage(self.db)

    def record(self, actor, note):
        text = f"{TITLE} {PATH} {note}"
        event = self.store.append_event("user", text, user_id=actor)
        for kind, value, surface in extract(text):
            self.store.add_auto_fact(
                kind, value, surface, user_id=actor, event_id=event
            )
        return f"event:{event}"

    def test_same_path_keeps_each_actors_own_evidence(self):
        first = self.record("alpha", "AlphaNote")
        second = self.record("beta", "BetaNote")
        for actor, own, other in (
            ("alpha", first, "BetaNote"),
            ("beta", second, "AlphaNote"),
        ):
            with self.subTest(actor=actor):
                hits = recall(self.store, actor, PATH)
                self.assertIn(own, [h["ref"] for h in hits])
                self.assertTrue(all(other not in h["text"] for h in hits))

    def test_english_name_cannot_match_another_actors_surface(self):
        self.record("alpha", "AlphaNote")
        self.record("beta", "BetaNote")
        self.assertEqual(recall(self.store, "alpha", "BetaNote"), [])

    def test_verified_fact_is_available_by_both_routes(self):
        self.record("alpha", "AlphaNote")
        for query in (PATH, "AlphaNote"):
            with self.subTest(query=query):
                hits = recall(self.store, "alpha", query)
                self.assertIn(f"fact:path:{PATH}", [h["ref"] for h in hits])

    def test_fact_needs_matching_source_not_only_matching_user_id(self):
        chat = self.store.append_event("user", "unrelated", user_id="alpha")
        tool = self.store.append_event("assistant", PATH, user_id="alpha", kind="tool")
        for source in (None, chat, tool, 999):
            with self.subTest(source=source):
                self.store.add_auto_fact(
                    "path", PATH, PATH, user_id="alpha", event_id=source
                )
                self.assertEqual(recall(self.store, "alpha", PATH), [])

    def test_empty_surface_requires_literal_value_in_the_source(self):
        event = self.store.append_event("user", PATH, user_id="alpha")
        other = "/srv/orchid/unverified.md"
        for path in (PATH, other):
            self.store.add_auto_fact("path", path, user_id="alpha", event_id=event)
        refs = [h["ref"] for h in recall(self.store, "alpha", PATH)]
        self.assertIn(f"fact:path:{PATH}", refs)
        self.assertNotIn(f"fact:path:{other}", refs)

    def test_matching_caption_does_not_verify_an_unrelated_path(self):
        event = self.store.append_event("user", TITLE, user_id="alpha")
        self.store.add_auto_fact("path", PATH, TITLE, user_id="alpha", event_id=event)
        self.assertEqual(recall(self.store, "alpha", PATH), [])

    def test_caption_alone_does_not_verify_a_value(self):
        text = "SyntheticNote   detail"
        event = self.store.append_event("user", text, user_id="alpha")
        for kind, value in (
            ("url", "https://example.invalid/fixture"),
            ("cmd", "git status"),
            ("error", "HTTP 401"),
            ("id", "DL000120"),
            ("file", "   "),
        ):
            self.store.add_auto_fact(kind, value, text, user_id="alpha", event_id=event)
        self.store.add_auto_fact(
            "id", "SyntheticNote", "   ", user_id="alpha", event_id=event
        )
        self.assertEqual(recall(self.store, "alpha", "SyntheticNote"), [])

    def test_normalized_facts_can_still_use_their_original_surface(self):
        text = "StatusReport: HTTP: 401 / git    status"
        event = self.store.append_event("user", text, user_id="alpha")
        for kind, value, surface in extract(text):
            self.store.add_auto_fact(
                kind, value, surface, user_id="alpha", event_id=event
            )
        hits = recall(self.store, "alpha", "StatusReport")
        self.assertIn("fact:error:HTTP 401", [h["ref"] for h in hits])
        self.assertIn("fact:cmd:git status", [h["ref"] for h in hits])

    def test_verify_before_applying_name_candidate_limit(self):
        self.record("alpha", "AlphaNote")
        with closing(self.store._conn()) as conn, conn:
            conn.executemany(
                "INSERT INTO auto_facts(kind,value,surface,user_id,hits,first_seen,last_seen)"
                " VALUES ('path', ?, 'AlphaNote', 'alpha', 8, 1, 1)",
                [(f"/srv/archive/{i}",) for i in range(12)],
            )
        hits = recall(self.store, "alpha", "AlphaNote")
        self.assertIn(f"fact:path:{PATH}", [h["ref"] for h in hits])

    def test_title_frequency_is_per_user(self):
        own = self.record("alpha", "AlphaNote")
        for actor, expected in (("beta", [own]), ("alpha", [])):
            with closing(self.store._conn()) as conn, conn:
                conn.executemany(
                    "INSERT INTO event_stream(user_id,role,content,created_at)"
                    " VALUES (?, 'user', ?, 1)",
                    [(actor, TITLE)] * 200,
                )
            self.assertEqual(
                [h["ref"] for h in recall(self.store, "alpha", TITLE)], expected
            )

    def test_unknown_user_does_not_open_shared_anonymous_history(self):
        for actor in ("", "  "):
            with self.subTest(actor=actor):
                self.record(actor, "Anonymous")
                self.assertEqual(recall(self.store, actor, PATH), [])

    def test_invalid_actor_does_not_alias_a_numeric_user(self):
        own = self.record("1", "AlphaNote")
        self.assertIn(own, [h["ref"] for h in recall(self.store, 1, PATH)])
        for actor in (True, None, 1.0, [1], "\ud800"):
            with self.subTest(actor=actor):
                self.assertEqual(recall(self.store, actor, PATH), [])

    def test_vector_route_only_returns_the_same_users_chat(self):
        for user, kind in (("alpha", "chat"), ("alpha", "tool"), ("beta", "chat")):
            event = self.store.append_event("user", kind, user_id=user, kind=kind)
            self.store.save_embedding(event, "event", struct.pack("2f", 1, 0))
            if user == "alpha" and kind == "chat":
                own = f"event:{event}"
        hits = recall(self.store, "alpha", "ArchiveProbe", query_vector=[1, 0])
        self.assertEqual([h["ref"] for h in hits], [own])

    def test_plugin_injection_only_shows_own_path_context(self):
        own = self.record("alpha", "AlphaNote")
        self.record("beta", "BetaNote")
        with patch.dict(sys.modules), patch.dict(os.environ, CYRENE_DB=self.db):
            base.install_astrbot_stubs()
            plugin = base.load_plugin_module().CyreneMemoryPlugin(
                None,
                {
                    "livingmemory_compat": {"enabled": False},
                    "embedding": {"enabled": False},
                    "memory_injection": {
                        "inject_l0": False,
                        "inject_l1": False,
                        "inject_l2": False,
                        "inject_livingmemory": False,
                    },
                },
            )
            block = asyncio.run(plugin._build_memory_block("alpha", PATH))
        self.assertIn(own, block)
        self.assertIn("AlphaNote", block)
        self.assertNotIn("BetaNote", block)


if __name__ == "__main__":
    unittest.main()
