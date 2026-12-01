from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from subtitle_studio import FontStudio  # noqa: E402
from subtitle_studio.errors import (  # noqa: E402
    InspectionMismatchError,
    MaterialUnavailableError,
    MountingError,
)
from subtitle_studio.mounting import (  # noqa: E402
    _solve_exact_cover,
    _parse_box,
    _parse_seams,
    explain_candidate,
)


def _two_by_two_studio() -> tuple[FontStudio, str, str]:
    tmp = tempfile.mkdtemp()
    studio = FontStudio(store_dir=tmp)
    pack = {
        "id": "sq",
        "fallback": "?",
        "glyphs": {"A": "shape", "?": "ask"},
        "primitives": {
            "shape": [{"op": "block", "x": 0, "y": 0, "w": 2, "h": 2}],
            "ask": [{"op": "block", "x": 0, "y": 0, "w": 1, "h": 1}],
        },
    }
    studio.import_dict(pack)
    lock = studio.lock_layout("A", package_id="sq", line_width=16)
    return studio, lock["lock_id"], tmp


def _hook_studio() -> tuple[FontStudio, str, str]:
    tmp = tempfile.mkdtemp()
    studio = FontStudio(store_dir=tmp)
    pack = {
        "id": "hook",
        "fallback": "?",
        "glyphs": {"A": "hook", "?": "ask"},
        "primitives": {
            "hook": [
                {"op": "block", "x": 0, "y": 0, "w": 2, "h": 1},
                {"op": "block", "x": 0, "y": 1, "w": 1, "h": 1},
                {"op": "block", "x": 0, "y": 2, "w": 1, "h": 1},
            ],
            "ask": [{"op": "block", "x": 0, "y": 0, "w": 1, "h": 1}],
        },
    }
    studio.import_dict(pack)
    lock = studio.lock_layout("A", package_id="hook", line_width=16)
    return studio, lock["lock_id"], tmp


SQUARE_DAMAGE = [[0, 0], [1, 0], [0, 1], [1, 1]]
HOOK_DAMAGE = [[0, 0], [1, 0], [0, 1], [0, 2]]


class MountingTests(unittest.TestCase):
    def test_two_by_two_needs_two_horizontal_and_is_ready(self) -> None:
        studio, lock_id, _ = _two_by_two_studio()
        bench = studio.mounting()
        insp = bench.seal_inspection(lock_id, SQUARE_DAMAGE)
        box = {
            "pieces": [
                {"piece_id": "h1", "orientation": "H"},
                {"piece_id": "h2", "orientation": "H"},
            ]
        }
        case = bench.plan_case(lock_id, insp["inspection_id"], box)
        self.assertEqual(case["status"], "ready")
        self.assertEqual(case["status_label"], "出库")
        self.assertEqual(case["record"], [[0, 0, "h1"], [1, 0, "h2"]])
        self.assertEqual(case["used_pieces"], ["h1", "h2"])
        self.assertEqual(case["unused_pieces"], [])

    def test_hook_has_four_cells_but_two_horizontal_cannot_fill(self) -> None:
        studio, lock_id, _ = _hook_studio()
        bench = studio.mounting()
        insp = bench.seal_inspection(lock_id, HOOK_DAMAGE)
        box = {
            "pieces": [
                {"piece_id": "h1", "orientation": "H"},
                {"piece_id": "h2", "orientation": "H"},
            ]
        }
        case = bench.plan_case(lock_id, insp["inspection_id"], box)
        self.assertEqual(case["status"], "awaiting_stock")
        self.assertEqual(case["status_label"], "候补")
        # Four cells each have a neighbour, yet no domino cover exists.
        self.assertEqual(len(case["repair_cells"]), 4)
        self.assertTrue(case["geometry_feasible"])  # tileable in principle
        self.assertEqual(case["record"], [])

    def test_square_one_horizontal_one_vertical_cannot_fill(self) -> None:
        studio, lock_id, _ = _two_by_two_studio()
        bench = studio.mounting()
        insp = bench.seal_inspection(lock_id, SQUARE_DAMAGE)
        box = {
            "pieces": [
                {"piece_id": "h1", "orientation": "H"},
                {"piece_id": "v1", "orientation": "V"},
            ]
        }
        case = bench.plan_case(lock_id, insp["inspection_id"], box)
        self.assertEqual(case["status"], "awaiting_stock")
        self.assertTrue(case["geometry_feasible"])

    def test_declared_complete_but_untileable_is_return_material(self) -> None:
        studio, lock_id, _ = _two_by_two_studio()
        bench = studio.mounting()
        insp = bench.seal_inspection(lock_id, SQUARE_DAMAGE)
        box = {
            "pieces": [
                {"piece_id": "h1", "orientation": "H"},
                {"piece_id": "v1", "orientation": "V"},
            ]
        }
        case = bench.plan_case(
            lock_id, insp["inspection_id"], box, declared_complete=True
        )
        self.assertEqual(case["status"], "return_material")
        self.assertEqual(case["status_label"], "退料")

    def test_lexicographic_minimum_matches_bruteforce(self) -> None:
        pieces = [
            ("h1", "H"),
            ("h2", "H"),
            ("v1", "V"),
            ("v2", "V"),
        ]
        cells = [(0, 0), (1, 0), (0, 1), (1, 1)]
        covers: list[list[tuple[int, int, str]]] = []

        def bt(rem, used, arr):
            if not rem:
                covers.append(arr[:])
                return
            c = min(rem, key=lambda p: (p[1], p[0]))
            x, y = c
            for pid, o in pieces:
                if pid in used:
                    continue
                n = (x + 1, y) if o == "H" else (x, y + 1)
                if n not in rem:
                    continue
                pair = tuple(sorted([c, n], key=lambda p: (p[1], p[0])))
                bt(rem - {c, n}, used | {pid}, arr + [(pair[0][1], pair[0][0], pid)])

        bt(set(cells), set(), [])
        best = sorted(min(covers, key=sorted))

        parsed, _ = _parse_box(
            {"pieces": [{"piece_id": p, "orientation": o} for p, o in pieces]}
        )
        arrangement = _solve_exact_cover(cells, _parse_seams(None), parsed)
        got = sorted(p.record() for p in arrangement)
        self.assertEqual(got, best)

    def test_forbidden_seam_blocks_that_join(self) -> None:
        repairs = [(0, 0), (1, 0), (0, 1), (1, 1)]
        pieces, _ = _parse_box(
            {
                "pieces": [
                    {"piece_id": "h1", "orientation": "H"},
                    {"piece_id": "h2", "orientation": "H"},
                ]
            }
        )
        seams = _parse_seams({"forbidden": [[[0, 0], [1, 0]]]})
        arrangement = _solve_exact_cover(repairs, seams, pieces)
        self.assertIsNone(arrangement)

    def test_explain_candidate_distinguishes_failure_modes(self) -> None:
        repair = {
            "width": 4,
            "height": 4,
            "ink": {(0, 0), (1, 0), (0, 1), (1, 1)},
            "repair_cells": [(0, 0), (1, 0), (0, 1), (1, 1)],
        }
        seams = _parse_seams({"forbidden": [[[0, 0], [1, 0]]]})

        intact = explain_candidate(repair, seams, {"orientation": "H", "x": 0, "y": 1})
        # (0,1),(1,1) are both repair cells -> not "intact"; this one is legal.
        self.assertTrue(intact["valid"])

        forbidden = explain_candidate(repair, seams, {"orientation": "H", "x": 0, "y": 0})
        self.assertTrue(forbidden["crosses_forbidden_seam"])
        self.assertFalse(forbidden["valid"])

        outside = explain_candidate(repair, seams, {"orientation": "V", "x": 0, "y": 2})
        self.assertIn("misses_repair_site", outside["problems"])

    def test_hand_filled_grid_is_rejected(self) -> None:
        studio, lock_id, _ = _two_by_two_studio()
        bench = studio.mounting()
        with self.assertRaises(InspectionMismatchError):
            bench.seal_inspection(lock_id, {"ink": [[0, 0]]})
        with self.assertRaises(InspectionMismatchError):
            bench.seal_inspection(lock_id, {"matrix": [[1, 1], [1, 1]]})

    def test_inspection_bound_to_original_lock(self) -> None:
        studio, lock_id, _ = _two_by_two_studio()
        bench = studio.mounting()
        insp = bench.seal_inspection(lock_id, SQUARE_DAMAGE)
        self.assertEqual(insp["lock_id"], lock_id)
        self.assertEqual(insp["canvas_hash"], bench.get_inspection(insp["inspection_id"])["canvas_hash"])
        # A damaged cell outside the canvas is refused.
        with self.assertRaises(InspectionMismatchError):
            bench.seal_inspection(lock_id, [[9, 9]])

    def test_second_process_reopens_same_diagram_and_verifies(self) -> None:
        studio, lock_id, store = _two_by_two_studio()
        bench = studio.mounting()
        insp = bench.seal_inspection(lock_id, SQUARE_DAMAGE)
        box = {
            "pieces": [
                {"piece_id": "h1", "orientation": "H"},
                {"piece_id": "h2", "orientation": "H"},
            ]
        }
        case = bench.plan_case(lock_id, insp["inspection_id"], box)
        first = bench.read_case_diagram(case["case_id"])

        other = FontStudio(store_dir=store).mounting()
        second = other.read_case_diagram(case["case_id"])
        self.assertEqual(first["diagram"], second["diagram"])
        self.assertEqual(first["record"], second["record"])
        self.assertTrue(other.verify_case(case["case_id"])["matches"])

    def test_issue_once_then_refuse_a_second_set(self) -> None:
        studio, lock_id, store = _two_by_two_studio()
        bench = studio.mounting()
        insp = bench.seal_inspection(lock_id, SQUARE_DAMAGE)
        box = {
            "pieces": [
                {"piece_id": "h1", "orientation": "H"},
                {"piece_id": "h2", "orientation": "H"},
            ]
        }
        case = bench.plan_case(lock_id, insp["inspection_id"], box)
        issued = bench.issue_case(case["case_id"])
        self.assertEqual(issued["issued_piece_ids"], ["h1", "h2"])

        with self.assertRaises(MaterialUnavailableError):
            bench.issue_case(case["case_id"])

        # A new process that reopens the original case cannot conjure a second set.
        other = FontStudio(store_dir=store).mounting()
        with self.assertRaises(MaterialUnavailableError):
            other.issue_case(case["case_id"])

    def test_pieces_issued_elsewhere_are_not_reused(self) -> None:
        studio, lock_id, store = _two_by_two_studio()
        bench = studio.mounting()
        insp = bench.seal_inspection(lock_id, SQUARE_DAMAGE)
        box = {
            "pieces": [
                {"piece_id": "h1", "orientation": "H"},
                {"piece_id": "h2", "orientation": "H"},
            ]
        }
        case = bench.plan_case(lock_id, insp["inspection_id"], box)
        bench.issue_case(case["case_id"])

        # Re-plan the same physical cells with the same box: the pieces are gone
        # from the drawer, so this new case cannot be ready.
        other = FontStudio(store_dir=store).mounting()
        case2 = other.plan_case(lock_id, insp["inspection_id"], box, case_id="case_second")
        self.assertEqual(case2["status"], "awaiting_stock")
        self.assertIn("h1", case2["issued_elsewhere"])

    def test_seams_roundtrip_and_whitelist(self) -> None:
        seams = _parse_seams({"allowed": [[[0, 0], [1, 0]]]})
        self.assertTrue(seams.permits((0, 0), (1, 0)))
        self.assertFalse(seams.permits((0, 0), (0, 1)))
        # Round-trip through the serialized form keeps semantics.
        again = _parse_seams(seams.to_dict())
        self.assertIsNotNone(again.allowed)
        self.assertTrue(again.permits((0, 0), (1, 0)))
        # A plain (no whitelist) policy permits everything except blacklist.
        plain = _parse_seams({"forbidden": []})
        self.assertIsNone(plain.allowed)


if __name__ == "__main__":
    unittest.main()
