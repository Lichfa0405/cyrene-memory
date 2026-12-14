import unittest

from experiments.handoff_segments import merge_handoff_sections as merge

TAG = "[cyrene-handoff/v1] "


class HandoffSectionsTest(unittest.TestCase):
    def test_update_preserves_unmentioned_sections(self):
        before = TAG + '{"进展":"草稿","阻塞":"缺样例","下一步":"复核"}'
        self.assertEqual(
            merge(before, {"进展": "已改"}),
            TAG + '{"下一步":"复核","进展":"已改","阻塞":"缺样例"}',
        )

    def test_clear_is_local_and_absent_clear_is_a_noop(self):
        before = TAG + '{"进展":"已改","阻塞":"缺样例"}'
        after = merge(before, {"卡点": None})
        self.assertEqual(after, TAG + '{"进展":"已改"}')
        self.assertEqual(merge(after, {"阻塞": None}), after)
        self.assertEqual(merge(after, {"进展": None}), "")

    def test_old_text_is_neither_parsed_nor_trimmed(self):
        for original in ("", " ", "\r\n", "进展：旧说法\r\n阻塞: 保留  \n", '{"进展":"备忘"}'):
            with self.subTest(original=original):
                self.assertEqual(merge(original, {"阻塞": None}), original)
                candidate = merge(original, {"进度": "新增"})
                prefix = original + "\n" if original else ""
                self.assertEqual(candidate, prefix + TAG + '{"进展":"新增"}')
                self.assertEqual(merge(candidate, {"进展": None}), original)

    def test_aliases_canonicalize_in_storage_and_patch(self):
        old = TAG + '{"进度":"旧","卡点":"缺样例"}'
        self.assertEqual(
            merge(old, {"进度": "新", "进展": "新", "后续": "验证"}),
            TAG + '{"下一步":"验证","进展":"新","阻塞":"缺样例"}',
        )

    def test_alias_conflicts_reject_entire_patch_in_either_order(self):
        before = merge("备忘", {"进展": "未改", "阻塞": "待复核"})
        for patch in ({"卡点": "A", "阻塞": "B"}, {"阻塞": None, "卡点": "A"}):
            for items in (patch.items(), reversed(patch.items())):
                with self.assertRaises(ValueError):
                    merge(before, {"进展": "不能部分生效", **dict(items)})
        self.assertEqual(merge(before, {}), before)

    def test_stored_duplicates_are_not_last_writer_wins(self):
        for payload in ('{"进展":"甲","进度":"乙"}', '{"下一步":"甲","下一步":"乙"}'):
            with self.assertRaises(ValueError):
                merge(TAG + payload, {"阻塞": "待复核"})

    def test_opaque_values_cannot_forge_a_second_trailer(self):
        value = "  逐字保留\n" + TAG + '{"进展":"另一段"}\r\n'
        first = merge("原文", {"卡点": value})
        second = merge(first, {"后续": "验证"})
        self.assertEqual(merge(second, {"下一步": None}), first)
        self.assertEqual(merge(first, {"阻塞": None}), "原文")

    def test_malformed_or_unknown_stored_format_fails_closed(self):
        bad = [
            "[cyrene-handoff/v2] {}",
            TAG + "{",
            TAG + "[]",
            TAG + '{"其他":"未定义"}',
            TAG + '{"进展":null}',
            TAG + '{"进展":["不猜格式"]}',
            TAG + '{"进展":"  "}',
            TAG + '{"进展":"\\ud800"}',
            TAG + "{}\n" + TAG + "{}",
            TAG + "{}\n另一条备忘",
        ]
        for trailer in bad:
            with self.subTest(trailer=trailer), self.assertRaises(ValueError):
                merge("原文\n" + trailer, {"进展": "更新"})

    def test_invalid_patch_does_not_mean_clear(self):
        for value in ("", " \t\n", "\x00", "\ud800", False, 0, b"x", [], {}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                merge(TAG + '{"阻塞":"仍有阻塞"}', {"阻塞": value})
        for patch in (None, [], {"未定义": "x"}, {"进展 ": None}, {1: "x"}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                merge("原文", patch)
        for summary in (None, b"x", "\x00", "\ud800"):
            with self.subTest(summary=summary), self.assertRaises(ValueError):
                merge(summary, {})

    def test_stable_noop_and_disjoint_updates(self):
        old = "备忘\n" + TAG + '{ "进展": "待确认" }'
        self.assertEqual(merge(old, {}), old)
        self.assertEqual(merge(old, {"进度": "待确认"}), old)
        left = merge(merge(old, {"卡点": "未复核"}), {"后续": "再读"})
        right = merge(merge(old, {"下一步": "再读"}), {"阻塞": "未复核"})
        self.assertEqual(left, right)
        self.assertEqual(merge(left, {"进展": None, "后续": None, "卡点": None}), "备忘")
