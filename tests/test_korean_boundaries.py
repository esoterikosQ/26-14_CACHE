import unittest
from collections import Counter

from scripts.diagnose_korean_boundaries import (boundary_flags, byte_roles, character_class, position_categories,
                                                summarize)


def ids(raw):
    return [1] + [value + 4 for value in raw]


class KoreanBoundaryDiagnosticTests(unittest.TestCase):
    def test_character_classes(self):
        self.assertEqual([character_class(c) for c in "가ㄱ漢 \na1.é😀"],
                         ["hangul", "jamo", "hanja", "space", "newline", "latin", "digit", "punct", "latin", "punct"])
        self.assertEqual(character_class("א"), "other")

    def test_byte_roles_mark_positions_and_cut_characters(self):
        raw = "가a".encode() + "나".encode()[:2]
        self.assertEqual(byte_roles(raw), [("hangul", 0), ("hangul", 1), ("hangul", 2), ("latin", 0),
                                           ("partial", 0), ("partial", 0)])
        self.assertEqual(byte_roles("가".encode()[1:] + b" "), [("partial", 0), ("partial", 0), ("space", 0)])

    def test_positions_cover_every_byte_after_the_first_and_the_virtual_slot(self):
        token_ids = ids("가 a가1".encode())
        categories = position_categories(token_ids)
        self.assertEqual(len(categories), len(token_ids) - 1)
        self.assertEqual(categories, [
            ("hangul:byte2", "inside_character"), ("hangul:byte3", "inside_character"),
            ("space:start", "class_change"), ("latin:start", "after_whitespace"),
            ("hangul:start", "class_change"), ("hangul:byte2", "inside_character"),
            ("hangul:byte3", "inside_character"), ("digit:start", "class_change"), ("virtual_next", "virtual_next")])
        self.assertEqual(position_categories(ids("가나".encode()))[2], ("hangul:start", "same_class"))
        self.assertEqual(position_categories(ids(".가".encode()))[0], ("hangul:start", "after_punct"))

    def test_boundary_flags_follow_the_label_positions(self):
        self.assertEqual(boundary_flags([1, 1, 2, 1], 4), [False, False, True, False, True])
        with self.assertRaises(ValueError):
            boundary_flags([1, 2], 4)

    def test_summary_rates_and_scores(self):
        rows = summarize({"x": Counter(positions=10, tp=2, fp=1, fn=2, tn=5, entropy_sum=5.)})
        self.assertEqual(rows["x"]["teacher_boundaries"], 4)
        self.assertEqual(rows["x"]["candidate_boundaries"], 3)
        self.assertAlmostEqual(rows["x"]["precision"], 2 / 3)
        self.assertAlmostEqual(rows["x"]["recall"], .5)
        self.assertAlmostEqual(rows["x"]["f1"], 4 / 7)
        self.assertAlmostEqual(rows["x"]["teacher_entropy_mean"], .5)
        empty = summarize({"y": Counter(positions=3, tn=3)})["y"]
        self.assertIsNone(empty["precision"])
        self.assertIsNone(empty["f1"])


if __name__ == "__main__":
    unittest.main()
