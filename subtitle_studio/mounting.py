"""Offline mounting-film repair workbench.

This module layers an *exact-cover* repair planner on top of the existing locked
canvas system.  Vocabulary (Chinese -> model):

* 锁定画布   locked canvas       a ``FontStudio`` lock read back by ``lock_id``.
* 实检图     inspection chart    a sealed record of detached-film cells bound to
                                the original lock by ``lock_id`` *and* a canvas
                                content hash.  A hand-filled grid is never
                                accepted in place of the sealed lock.
* 待修墨格   repair cells        ``ink(lock) ∩ damaged(inspection)``.
* 封片       mounting piece      a uniquely numbered, pre-glued, *oriented*
                                domino: it covers exactly two horizontally or
                                vertically adjacent cells, cannot be rotated,
                                cut, or overlapped.
* 缝         seam / edge         each adjacency is allowed or forbidden per edge;
                                a forbidden "cross-page" seam may never join.
* 落点册     placement ledger    an exact cover of the repair cells; the chosen
                                arrangement is the lexicographically smallest
                                record of ``(first_cell_row, first_cell_col,
                                piece_id)``.
* 出库/候补/退料  statuses        ready / awaiting_stock / return_material.

Coordinates are ``(x, y) = (column, row)`` throughout, matching package ops and
``canvas.paint(x, y)``.  The canonical record orders by ``(row, column)``.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Sequence
import json

from .canonical import canonical_hash
from .errors import (
    InspectionMismatchError,
    MaterialUnavailableError,
    MountingError,
    MountingSearchError,
)

# ---------------------------------------------------------------------------
# value types
# ---------------------------------------------------------------------------

Cell = tuple[int, int]

_HORIZONTAL = {"h", "horizontal", "横", "横片"}
_VERTICAL = {"v", "vertical", "竖", "竖片", "纵"}

STATUS_LABELS = {
    "ready": "出库",
    "awaiting_stock": "候补",
    "return_material": "退料",
}


@dataclass(frozen=True)
class Piece:
    """One physically numbered, pre-glued, non-rotatable domino."""

    piece_id: str
    orientation: str  # "H" (horizontal) or "V" (vertical)

    def to_dict(self) -> dict[str, str]:
        return {"piece_id": self.piece_id, "orientation": self.orientation}


@dataclass(frozen=True)
class Placement:
    piece_id: str
    orientation: str
    cells: tuple[Cell, ...]  # sorted by (row, col); cells[0] is the first cell

    @property
    def first_cell(self) -> Cell:
        return self.cells[0]

    @property
    def row(self) -> int:
        return self.cells[0][1]

    @property
    def column(self) -> int:
        return self.cells[0][0]

    def record(self) -> tuple[int, int, str]:
        return (self.row, self.column, self.piece_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "piece_id": self.piece_id,
            "orientation": self.orientation,
            "cells": [[x, y] for x, y in self.cells],
            "first_cell": [self.cells[0][0], self.cells[0][1]],
            "row": self.row,
            "column": self.column,
        }


@dataclass(frozen=True)
class Seams:
    """Per-edge seam policy.

    ``forbidden`` is an absolute blacklist; ``allowed`` (when not ``None``) is a
    whitelist.  Both are keyed by the normalized ``_edge_key`` of an adjacency.
    """

    forbidden: frozenset[tuple[Cell, Cell]] = frozenset()
    allowed: frozenset[tuple[Cell, Cell]] | None = None

    def permits(self, a: Cell, b: Cell) -> bool:
        key = _edge_key(a, b)
        if key in self.forbidden:
            return False
        if self.allowed is not None and key not in self.allowed:
            return False
        return True

    def to_dict(self) -> dict[str, Any]:
        return {
            "forbidden": [[list(a), list(b)] for a, b in sorted(self.forbidden)],
            "allowed": (
                None
                if self.allowed is None
                else [[list(a), list(b)] for a, b in sorted(self.allowed)]
            ),
        }


# ---------------------------------------------------------------------------
# parsing / normalization helpers
# ---------------------------------------------------------------------------

def _row_col(cell: Cell) -> tuple[int, int]:
    """Sort key: first by row (y), then by column (x)."""

    return (cell[1], cell[0])


def _edge_key(a: Cell, b: Cell) -> tuple[Cell, Cell]:
    return (a, b) if a <= b else (b, a)


def _as_cell(value: Any, what: str) -> Cell:
    if isinstance(value, (list, tuple)) and len(value) == 2:
        x, y = value
        if isinstance(x, bool) or isinstance(y, bool) or not isinstance(x, int) or not isinstance(y, int):
            raise MountingError(f"{what}: cell must be two integers")
        return (x, y)
    raise MountingError(f"{what}: cell must be [x, y]")


def _normalize_orientation(value: Any, what: str) -> str:
    if not isinstance(value, str):
        raise MountingError(f"{what}: orientation must be a string")
    key = value.strip().lower()
    if key in _HORIZONTAL:
        return "H"
    if key in _VERTICAL:
        return "V"
    raise MountingError(f"{what}: orientation must be H/horizontal or V/vertical")


def _parse_box(raw: Any, *, declared_complete: bool | None = None) -> tuple[list[Piece], bool]:
    complete = bool(declared_complete) if declared_complete is not None else False

    if isinstance(raw, dict):
        if "declared_complete" in raw:
            complete = bool(raw["declared_complete"])
        elif "complete" in raw:
            complete = bool(raw["complete"])

        if "pieces" in raw or "inventory" in raw:
            entries = raw.get("pieces", raw.get("inventory"))
        else:
            # Treat the object as orientation groups, ignoring flag keys.
            entries = {
                key: value
                for key, value in raw.items()
                if key not in {"declared_complete", "complete"}
            }
    else:
        entries = raw

    if isinstance(entries, dict):
        # {"H": ["h1", "h2"], "V": ["v1"]}
        expanded: list[dict[str, Any]] = []
        for orient, ids in entries.items():
            if not isinstance(ids, list):
                raise MountingError("box orientation groups must be lists of piece ids")
            for pid in ids:
                expanded.append({"piece_id": pid, "orientation": orient})
        entries = expanded

    if not isinstance(entries, list):
        raise MountingError("box must be a list of pieces or {'pieces': [...]}")

    pieces: list[Piece] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries):
        if isinstance(entry, str):
            raise MountingError(
                f"piece[{index}]: string ids are ambiguous; give "
                f"{{'piece_id': ..., 'orientation': 'H'|'V'}}"
            )
        if not isinstance(entry, dict):
            raise MountingError(f"piece[{index}]: must be an object")
        pid = entry.get("piece_id", entry.get("id", entry.get("number")))
        if not isinstance(pid, str) or not pid:
            raise MountingError(f"piece[{index}]: needs a non-empty piece_id")
        if pid in seen:
            raise MountingError(f"duplicate piece id {pid!r}")
        seen.add(pid)
        orientation = _normalize_orientation(
            entry.get("orientation", entry.get("o")), f"piece {pid!r}"
        )
        pieces.append(Piece(pid, orientation))

    pieces.sort(key=lambda p: p.piece_id)
    return pieces, complete


def _parse_edge_list(raw: Any, what: str) -> frozenset[tuple[Cell, Cell]]:
    if raw is None:
        return frozenset()
    if not isinstance(raw, (list, tuple)):
        raise MountingError(f"{what}: expected a list of edges")
    edges: set[tuple[Cell, Cell]] = set()
    for i, edge in enumerate(raw):
        if isinstance(edge, dict):
            a = edge.get("a", edge.get("from"))
            b = edge.get("b", edge.get("to"))
        elif isinstance(edge, (list, tuple)) and len(edge) == 2:
            a, b = edge
        else:
            raise MountingError(f"{what}[{i}]: edge must be a pair of cells or {{'a':..,'b':..}}")
        ca = _as_cell(a, f"{what}[{i}].a")
        cb = _as_cell(b, f"{what}[{i}].b")
        if abs(ca[0] - cb[0]) + abs(ca[1] - cb[1]) != 1:
            raise MountingError(f"{what}[{i}]: seam endpoints must be orthogonally adjacent")
        edges.add(_edge_key(ca, cb))
    return frozenset(edges)


def _parse_seams(raw: Any) -> Seams:
    if raw is None:
        return Seams()
    if not isinstance(raw, dict):
        raise MountingError("seams must be a JSON object")
    forbidden = _parse_edge_list(raw.get("forbidden"), "seams.forbidden")
    allowed: frozenset[tuple[Cell, Cell]] | None = None
    if raw.get("allowed") is not None:
        allowed = _parse_edge_list(raw.get("allowed"), "seams.allowed")
    return Seams(forbidden=forbidden, allowed=allowed)


# ---------------------------------------------------------------------------
# exact-cover solver
# ---------------------------------------------------------------------------

def _first_uncovered(repair_sorted: Sequence[Cell], occupied: set[Cell]) -> Cell | None:
    for cell in repair_sorted:
        if cell not in occupied:
            return cell
    return None


def _solve_exact_cover(
    repair_cells: Sequence[Cell],
    seams: Seams,
    pieces: Sequence[Piece],
    *,
    node_budget: int = 500_000,
) -> list[Placement] | None:
    """Return the lexicographically smallest exact cover, or ``None``.

    The search always fills the first uncovered cell in ``(row, column)`` order
    and tries available pieces in ascending ``piece_id`` order.  Because every
    domino covering the first uncovered cell must start on that cell (its other
    cell can only be to the right or below), this greedy order yields the
    canonical minimum record.
    """

    repair_set = set(repair_cells)
    repair_sorted = sorted(repair_cells, key=_row_col)
    by_id = sorted(pieces, key=lambda p: p.piece_id)

    occupied: set[Cell] = set()
    used: set[str] = set()
    arrangement: list[Placement] = []
    nodes = 0

    def dfs() -> bool:
        nonlocal nodes
        nodes += 1
        if nodes > node_budget:
            raise MountingSearchError(
                f"exact-cover search exceeded {node_budget} nodes"
            )
        cell = _first_uncovered(repair_sorted, occupied)
        if cell is None:
            return True
        x, y = cell
        for piece in by_id:
            if piece.piece_id in used:
                continue
            neighbour = (x + 1, y) if piece.orientation == "H" else (x, y + 1)
            if neighbour not in repair_set or neighbour in occupied:
                continue
            if not seams.permits(cell, neighbour):
                continue
            cells = tuple(sorted((cell, neighbour), key=_row_col))
            arrangement.append(Placement(piece.piece_id, piece.orientation, cells))
            occupied.update(cells)
            used.add(piece.piece_id)
            if dfs():
                return True
            arrangement.pop()
            used.discard(piece.piece_id)
            occupied.difference_update(cells)
        return False

    return list(arrangement) if dfs() else None


def _geometry_feasible(
    repair_cells: Sequence[Cell],
    seams: Seams,
    *,
    node_budget: int = 500_000,
) -> bool:
    """Can an *unlimited* supply of both orientations cover the repair cells?"""

    repair_set = set(repair_cells)
    repair_sorted = sorted(repair_cells, key=_row_col)
    if len(repair_cells) % 2:
        return False

    occupied: set[Cell] = set()
    failed: set[frozenset[Cell]] = set()
    nodes = 0

    def dfs() -> bool:
        nonlocal nodes
        nodes += 1
        if nodes > node_budget:
            raise MountingSearchError(
                f"feasibility search exceeded {node_budget} nodes"
            )
        key = frozenset(occupied)
        if key in failed:
            return False
        cell = _first_uncovered(repair_sorted, occupied)
        if cell is None:
            return True
        x, y = cell
        for neighbour in ((x + 1, y), (x, y + 1)):
            if neighbour not in repair_set or neighbour in occupied:
                continue
            if not seams.permits(cell, neighbour):
                continue
            pair = (cell, neighbour)
            occupied.update(pair)
            if dfs():
                return True
            occupied.difference_update(pair)
        failed.add(key)
        return False

    return dfs()


# ---------------------------------------------------------------------------
# inspection / repair-set derivation
# ---------------------------------------------------------------------------

def _canvas_hash(width: int, height: int, matrix: list[list[int]]) -> str:
    return canonical_hash({"width": width, "height": height, "matrix": matrix})


def _reject_hand_filled(raw: Any) -> None:
    """A hand-filled grid may not stand in for the sealed lock."""

    if isinstance(raw, dict):
        for banned in ("ink", "matrix", "grid", "cells", "canvas", "ink_cells"):
            if banned in raw:
                raise InspectionMismatchError(
                    f"inspection may not carry a hand-filled {banned!r}; "
                    "derive ink from the sealed lock instead"
                )


def _derive_repair_set(
    width: int,
    height: int,
    matrix: list[list[int]],
    inspection: dict[str, Any],
) -> dict[str, Any]:
    _reject_hand_filled(inspection)

    damaged_raw = inspection.get("damaged")
    if not isinstance(damaged_raw, list) or not damaged_raw:
        # An empty inspection is meaningful (nothing detached) but must be
        # explicit; reject a missing field so a blank chart is not implicit.
        if damaged_raw is None:
            raise InspectionMismatchError("inspection must declare a 'damaged' list")
    damaged = {_as_cell(value, "inspection.damaged") for value in damaged_raw}
    for x, y in damaged:
        if not (0 <= x < width and 0 <= y < height):
            raise InspectionMismatchError(
                f"inspection marks ({x}, {y}) outside the locked {width}x{height} canvas"
            )

    ink = {
        (x, y)
        for y in range(height)
        for x in range(width)
        if matrix[y][x]
    }
    repair = sorted(ink & damaged, key=_row_col)
    ignored = sorted(damaged - ink, key=_row_col)
    return {
        "ink": ink,
        "damaged": damaged,
        "repair_cells": repair,
        "ignored_damaged_non_ink": ignored,
        "width": width,
        "height": height,
    }


# ---------------------------------------------------------------------------
# diagrams and candidate explanation
# ---------------------------------------------------------------------------

def _render_diagram(
    repair: dict[str, Any],
    placements: Sequence[Placement],
    *,
    ready: bool,
) -> dict[str, Any]:
    width, height = repair["width"], repair["height"]
    ink: set[Cell] = repair["ink"]
    repair_set = set(repair["repair_cells"])

    grid = [["·"] * width for _ in range(height)]
    for (x, y) in ink:
        grid[y][x] = "█"
    for (x, y) in repair_set:
        grid[y][x] = "✗" if not ready else "·"

    legend: dict[str, str] = {}
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    for index, placement in enumerate(placements):
        symbol = alphabet[index % len(alphabet)]
        legend[symbol] = placement.piece_id
        for (x, y) in placement.cells:
            grid[y][x] = symbol

    unicode_art = "\n".join("".join(row) for row in grid)
    return {"unicode": unicode_art, "legend": legend}


def _parse_candidate(raw: Any) -> tuple[tuple[Cell, ...], str | None]:
    if not isinstance(raw, dict):
        raise MountingError("candidate must be an object")

    piece_id = raw.get("piece_id")
    if piece_id is not None and not isinstance(piece_id, str):
        raise MountingError("candidate.piece_id must be a string")

    if "cells" in raw:
        cells_raw = raw["cells"]
        if not isinstance(cells_raw, list) or len(cells_raw) != 2:
            raise MountingError("candidate.cells must list exactly two cells")
        cells = tuple(_as_cell(value, "candidate.cells") for value in cells_raw)
        return tuple(sorted(cells, key=_row_col)), piece_id

    if "orientation" in raw or "o" in raw:
        orientation = _normalize_orientation(raw.get("orientation", raw.get("o")), "candidate")
        origin = raw.get("origin")
        if origin is not None:
            x, y = _as_cell(origin, "candidate.origin")
        else:
            x = raw.get("x")
            y = raw.get("y")
            if not isinstance(x, int) or isinstance(x, bool) or not isinstance(y, int) or isinstance(y, bool):
                raise MountingError("candidate needs integer x/y or an origin")
        cells = ((x, y), (x + 1, y)) if orientation == "H" else ((x, y), (x, y + 1))
        return tuple(sorted(cells, key=_row_col)), piece_id

    raise MountingError("candidate needs 'cells' or 'orientation' plus x/y")


def explain_candidate(
    repair: dict[str, Any],
    seams: Seams,
    candidate: Any,
) -> dict[str, Any]:
    """Explain why one candidate piece is or is not a legal repair placement."""

    cells, piece_id = _parse_candidate(candidate)
    repair_set: set[Cell] = set(repair["repair_cells"])
    ink: set[Cell] = repair["ink"]
    width, height = repair["width"], repair["height"]

    problems: list[str] = []
    touches_intact: list[list[int]] = []
    covers_non_ink: list[list[int]] = []
    covered_repair: list[list[int]] = []
    out_of_bounds: list[list[int]] = []

    for (x, y) in cells:
        if not (0 <= x < width and 0 <= y < height):
            out_of_bounds.append([x, y])
            continue
        if (x, y) in repair_set:
            covered_repair.append([x, y])
        elif (x, y) in ink:
            touches_intact.append([x, y])
        else:
            covers_non_ink.append([x, y])

    a, b = cells
    adjacent = abs(a[0] - b[0]) + abs(a[1] - b[1]) == 1
    forbidden = adjacent and not seams.permits(a, b)

    if len(cells) != 2:
        problems.append("not_two_cells")
    if not adjacent:
        problems.append("not_adjacent")
    if out_of_bounds:
        problems.append("out_of_bounds")
    if touches_intact:
        problems.append("touches_intact_ink")
    if covers_non_ink:
        problems.append("covers_non_ink")
    if forbidden:
        problems.append("crosses_forbidden_seam")
    misses_repair_site = not covered_repair
    if misses_repair_site:
        problems.append("misses_repair_site")

    valid = (
        len(cells) == 2
        and adjacent
        and not out_of_bounds
        and not touches_intact
        and not covers_non_ink
        and not forbidden
        and bool(covered_repair)
    )

    if valid:
        summary = "candidate is a legal repair placement"
    else:
        readable = {
            "touches_intact_ink": "touches intact ink",
            "crosses_forbidden_seam": "crosses a forbidden seam",
            "misses_repair_site": "misses the repair site",
            "covers_non_ink": "covers non-ink paper",
            "out_of_bounds": "leaves the canvas",
            "not_adjacent": "is not two adjacent cells",
            "not_two_cells": "is not exactly two cells",
        }
        summary = "candidate " + ", ".join(readable.get(p, p) for p in problems)

    return {
        "piece_id": piece_id,
        "cells": [[x, y] for x, y in cells],
        "valid": valid,
        "touches_intact_ink": touches_intact,
        "covers_non_ink": covers_non_ink,
        "covered_repair_cells": covered_repair,
        "crosses_forbidden_seam": forbidden,
        "misses_repair_site": misses_repair_site,
        "out_of_bounds": out_of_bounds,
        "problems": problems,
        "summary": summary,
    }


# ---------------------------------------------------------------------------
# the workbench
# ---------------------------------------------------------------------------

class MountingWorkbench:
    """An offline, file-backed workbench for mounted-film repair cases.

    Inspections, piece boxes and sealed cases are written as JSON under the
    ``FontStudio`` store, so a second librarian process can reopen the actual
    retained placement diagram and verify it.
    """

    def __init__(self, studio: Any):
        from .studio import FontStudio  # local import to avoid a cycle

        if not isinstance(studio, FontStudio):
            raise TypeError("MountingWorkbench needs a FontStudio")
        self.studio = studio
        self.store_dir: Path | None = studio.store_dir
        self._inspections: dict[str, dict[str, Any]] = {}
        self._cases: dict[str, dict[str, Any]] = {}
        self._boxes: dict[str, dict[str, Any]] = {}
        self._ledger: dict[str, Any] = {"piece_issues": {}}
        if self.store_dir is not None:
            for sub in ("inspections", "cases", "boxes"):
                (self.store_dir / sub).mkdir(parents=True, exist_ok=True)
            self._load_ledger()

    # ---------- persistence ----------

    def _path(self, kind: str, name: str) -> Path:
        assert self.store_dir is not None
        return self.store_dir / kind / f"{name}.json"

    def _write(self, path: Path, payload: Any) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        tmp.replace(path)

    def _read(self, path: Path) -> dict[str, Any]:
        return json.loads(path.read_text(encoding="utf-8"))

    def _load_ledger(self) -> None:
        assert self.store_dir is not None
        path = self.store_dir / "piece_ledger.json"
        if path.exists():
            self._ledger = json.loads(path.read_text(encoding="utf-8"))
            self._ledger.setdefault("piece_issues", {})

    def _save_ledger(self) -> None:
        if self.store_dir is None:
            return
        self._write(self.store_dir / "piece_ledger.json", self._ledger)

    # ---------- inspections ----------

    def seal_inspection(
        self,
        lock_id: str,
        damaged: Any,
        *,
        inspection_id: str | None = None,
    ) -> dict[str, Any]:
        """Bind an actual inspection chart to a sealed lock revision."""

        _reject_hand_filled(damaged)
        if not isinstance(damaged, list):
            raise MountingError("damaged must be a list of cells")
        damaged_cells = sorted({_as_cell(value, "damaged") for value in damaged}, key=_row_col)

        lock = self.studio.get_lock(lock_id)
        canvas = self.studio.read_canvas(lock_id)
        for (x, y) in damaged_cells:
            if not (0 <= x < canvas.width and 0 <= y < canvas.height):
                raise InspectionMismatchError(
                    f"damaged cell ({x}, {y}) is outside the locked {canvas.width}x{canvas.height} canvas"
                )

        chash = _canvas_hash(canvas.width, canvas.height, canvas.matrix)
        body = {
            "schema": "mounting-inspection/1",
            "lock_id": lock["lock_id"],
            "package_id": lock.get("package_id"),
            "package_hash": lock.get("package_hash"),
            "admission_id": lock.get("admission_id"),
            "canvas_width": canvas.width,
            "canvas_height": canvas.height,
            "canvas_hash": chash,
            "damaged": [[x, y] for x, y in damaged_cells],
            "source": "sealed_lock_actual_inspection",
        }
        insp_id = inspection_id or "insp_" + canonical_hash(body)[:20]
        record = dict(body, inspection_id=insp_id)

        existing = self._inspections.get(insp_id)
        if existing is None and self.store_dir is not None:
            path = self._path("inspections", insp_id)
            if path.exists():
                existing = self._read(path)
        if existing is not None:
            if canonical_hash(existing) != canonical_hash(record):
                raise MountingError(f"inspection id {insp_id!r} is already sealed differently")
            return existing

        self._inspections[insp_id] = record
        if self.store_dir is not None:
            self._write(self._path("inspections", insp_id), record)
        return record

    def get_inspection(self, inspection_id: str) -> dict[str, Any]:
        if inspection_id in self._inspections:
            return self._inspections[inspection_id]
        if self.store_dir is not None:
            path = self._path("inspections", inspection_id)
            if path.exists():
                record = self._read(path)
                self._inspections[inspection_id] = record
                return record
        raise MountingError(f"unknown inspection {inspection_id!r}")

    def list_inspections(self) -> list[dict[str, Any]]:
        records: dict[str, dict[str, Any]] = dict(self._inspections)
        if self.store_dir is not None:
            for path in sorted((self.store_dir / "inspections").glob("*.json")):
                if path.stem not in records:
                    records[path.stem] = self._read(path)
        return [records[key] for key in sorted(records)]

    # ---------- piece boxes ----------

    def save_box(self, box: Any, *, box_id: str | None = None) -> dict[str, Any]:
        pieces, complete = _parse_box(box)
        body = {
            "schema": "mounting-box/1",
            "pieces": [p.to_dict() for p in pieces],
            "declared_complete": complete,
        }
        bid = box_id or "box_" + canonical_hash(body)[:20]
        record = dict(body, box_id=bid)
        self._boxes[bid] = record
        if self.store_dir is not None:
            self._write(self._path("boxes", bid), record)
        return record

    def get_box(self, box_id: str) -> dict[str, Any]:
        if box_id in self._boxes:
            return self._boxes[box_id]
        if self.store_dir is not None:
            path = self._path("boxes", box_id)
            if path.exists():
                record = self._read(path)
                self._boxes[box_id] = record
                return record
        raise MountingError(f"unknown box {box_id!r}")

    # ---------- sealed cases ----------

    def plan_case(
        self,
        lock_id: str,
        inspection_id: str,
        box: Any,
        seams: Any = None,
        *,
        case_id: str | None = None,
        declared_complete: bool | None = None,
    ) -> dict[str, Any]:
        """Seal a repair plan and persist its actual placement ledger."""

        inspection = self.get_inspection(inspection_id)
        if inspection.get("lock_id") != lock_id:
            raise InspectionMismatchError(
                f"inspection {inspection_id!r} belongs to lock {inspection.get('lock_id')!r}, "
                f"not {lock_id!r}"
            )

        canvas = self.studio.read_canvas(lock_id)
        current_hash = _canvas_hash(canvas.width, canvas.height, canvas.matrix)
        if current_hash != inspection.get("canvas_hash"):
            raise InspectionMismatchError(
                f"inspection {inspection_id!r} was not taken from the current locked canvas"
            )

        repair = _derive_repair_set(canvas.width, canvas.height, canvas.matrix, inspection)
        pieces, box_complete = _parse_box(box)
        if declared_complete is not None:
            box_complete = bool(declared_complete)
        seam_policy = _parse_seams(seams)

        # Pieces already requisitioned for another sealed case are no longer
        # in the drawer; a new case may not count on them or hand them out again.
        issued = self._ledger["piece_issues"]
        available = [p for p in pieces if p.piece_id not in issued]
        issued_elsewhere = sorted(p.piece_id for p in pieces if p.piece_id in issued)

        arrangement = _solve_exact_cover(repair["repair_cells"], seam_policy, available)
        geometry_ok = _geometry_feasible(repair["repair_cells"], seam_policy)

        ready = arrangement is not None
        if ready:
            status = "ready"
            reasons = ["exact_cover_found"]
        elif box_complete:
            status = "return_material"
            reasons = ["declared_complete_but_no_exact_cover"]
        else:
            status = "awaiting_stock"
            reasons = ["inventory_insufficient_for_exact_cover"]
        if not geometry_ok:
            reasons.append("not_tileable_even_with_unlimited_pieces")
        if issued_elsewhere:
            reasons.append("some_pieces_issued_elsewhere")

        placements = arrangement or []
        used_pieces = [p.piece_id for p in placements]
        used_set = set(used_pieces)
        unused_pieces = [p.piece_id for p in available if p.piece_id not in used_set]

        box_hash = canonical_hash(
            {"pieces": [p.to_dict() for p in pieces], "declared_complete": box_complete}
        )
        seams_hash = canonical_hash(seam_policy.to_dict())

        body = {
            "schema": "mounting-case/1",
            "lock_id": lock_id,
            "package_id": inspection.get("package_id"),
            "package_hash": inspection.get("package_hash"),
            "admission_id": inspection.get("admission_id"),
            "inspection_id": inspection_id,
            "canvas_hash": inspection.get("canvas_hash"),
            "canvas_width": canvas.width,
            "canvas_height": canvas.height,
            "ink_cells": [[x, y] for x, y in sorted(repair["ink"], key=_row_col)],
            "damaged": [[x, y] for x, y in sorted(repair["damaged"], key=_row_col)],
            "ignored_damaged_non_ink": [
                [x, y] for x, y in repair["ignored_damaged_non_ink"]
            ],
            "repair_cells": [[x, y] for x, y in repair["repair_cells"]],
            "status": status,
            "status_label": STATUS_LABELS[status],
            "reasons": reasons,
            "geometry_feasible": geometry_ok,
            "declared_complete": box_complete,
            "box_hash": box_hash,
            "seams_hash": seams_hash,
            "seams": seam_policy.to_dict(),
            "box_pieces": [p.to_dict() for p in pieces],
            "issued_elsewhere": issued_elsewhere,
            "issued_elsewhere_pieces": issued_elsewhere,
            "unused_pieces": unused_pieces,
            "used_pieces": used_pieces,
            "record": [list(p.record()) for p in sorted(placements, key=lambda p: p.record())],
            "arrangement": [p.to_dict() for p in sorted(placements, key=lambda p: p.record())],
            "issued": False,
            "issued_piece_ids": [],
        }

        cid = case_id or "case_" + canonical_hash(
            {
                "lock_id": lock_id,
                "inspection_id": inspection_id,
                "box_hash": box_hash,
                "seams_hash": seams_hash,
            }
        )[:20]
        record = dict(body, case_id=cid)

        existing = self._get_case_or_none(cid)
        if existing is not None:
            if canonical_hash(existing) != canonical_hash(record):
                raise MountingError(
                    f"case id {cid!r} is already sealed by a different plan; "
                    "refusing to hand a second set"
                )
            return existing

        self._cases[cid] = record
        if self.store_dir is not None:
            self._write(self._path("cases", cid), record)
        return record

    def _get_case_or_none(self, case_id: str) -> dict[str, Any] | None:
        if case_id in self._cases:
            return self._cases[case_id]
        if self.store_dir is not None:
            path = self._path("cases", case_id)
            if path.exists():
                record = self._read(path)
                self._cases[case_id] = record
                return record
        return None

    def get_case(self, case_id: str) -> dict[str, Any]:
        record = self._get_case_or_none(case_id)
        if record is None:
            raise MountingError(f"unknown case {case_id!r}")
        return record

    def list_cases(self) -> list[dict[str, Any]]:
        records: dict[str, dict[str, Any]] = dict(self._cases)
        if self.store_dir is not None:
            for path in sorted((self.store_dir / "cases").glob("*.json")):
                if path.stem not in records:
                    records[path.stem] = self._read(path)
        return [records[key] for key in sorted(records)]

    def open_case(self, case_id: str) -> dict[str, Any]:
        """Reopen a sealed case and render its retained placement diagram."""

        case = self.get_case(case_id)
        repair = {
            "width": case["canvas_width"],
            "height": case["canvas_height"],
            "ink": {tuple(cell) for cell in case["ink_cells"]},
            "repair_cells": [tuple(cell) for cell in case["repair_cells"]],
        }
        placements = [
            Placement(
                item["piece_id"],
                item["orientation"],
                tuple((x, y) for x, y in item["cells"]),
            )
            for item in case["arrangement"]
        ]
        diagram = _render_diagram(repair, placements, ready=case["status"] == "ready")
        opened = dict(case)
        opened["diagram"] = diagram["unicode"]
        opened["legend"] = diagram["legend"]
        opened["record"] = [list(p.record()) for p in placements]
        return opened

    def read_case_diagram(self, case_id: str) -> dict[str, Any]:
        opened = self.open_case(case_id)
        return {
            "case_id": case_id,
            "status": opened["status"],
            "status_label": opened["status_label"],
            "diagram": opened["diagram"],
            "legend": opened["legend"],
            "record": opened["record"],
            "used_pieces": opened["used_pieces"],
            "unused_pieces": opened["unused_pieces"],
        }

    def explain_case_candidate(self, case_id: str, candidate: Any) -> dict[str, Any]:
        case = self.get_case(case_id)
        repair = {
            "width": case["canvas_width"],
            "height": case["canvas_height"],
            "ink": {tuple(cell) for cell in case["ink_cells"]},
            "repair_cells": [tuple(cell) for cell in case["repair_cells"]],
        }
        seams = _parse_seams(case.get("seams"))
        return explain_candidate(repair, seams, candidate)

    # ---------- issuing materials ----------

    def issue_case(self, case_id: str) -> dict[str, Any]:
        """Requisition the sealed set from the box exactly once.

        A second issue of the same case would hand out already-used material,
        so it is refused instead of silently producing a second set.
        """

        case = self.get_case(case_id)
        if case["status"] != "ready":
            raise MountingError(
                f"case {case_id!r} is {case['status']} ({case['status_label']}); "
                "no complete set can be issued"
            )

        issues: dict[str, str] = self._ledger["piece_issues"]
        used = list(case["used_pieces"])
        already = [pid for pid in used if pid in issues]
        if already:
            raise MaterialUnavailableError(case_id, already, used_elsewhere=True)

        for pid in used:
            issues[pid] = case_id
        self._save_ledger()

        case = dict(case)
        case["issued"] = True
        case["issued_piece_ids"] = used
        self._cases[case_id] = case
        if self.store_dir is not None:
            self._write(self._path("cases", case_id), case)

        return {
            "case_id": case_id,
            "status": "issued",
            "status_label": "出库",
            "issued_piece_ids": used,
            "record": case["record"],
            "unused_pieces": case["unused_pieces"],
            "diagram": self.read_case_diagram(case_id)["diagram"],
        }

    def piece_issue_map(self) -> dict[str, str]:
        return dict(self._ledger["piece_issues"])

    # ---------- verification ----------

    def verify_case(self, case_id: str) -> dict[str, Any]:
        """Recompute the plan from the sealed lock/inspection and compare.

        This proves the retained diagram still matches what the actual locked
        canvas and inspection imply (no hand-substituted grid).
        """

        case = self.get_case(case_id)
        canvas = self.studio.read_canvas(case["lock_id"])
        if _canvas_hash(canvas.width, canvas.height, canvas.matrix) != case["canvas_hash"]:
            raise InspectionMismatchError(
                f"lock {case['lock_id']!r} no longer matches the case canvas hash"
            )
        inspection = self.get_inspection(case["inspection_id"])
        repair = _derive_repair_set(
            canvas.width, canvas.height, canvas.matrix, inspection
        )
        pieces, complete = _parse_box(case["box_pieces"])
        if "declared_complete" in case:
            complete = bool(case["declared_complete"])
        # Replay under the same availability the plan was sealed with: pieces
        # that had already been issued elsewhere were never candidates then.
        issued_elsewhere = set(case.get("issued_elsewhere", []))
        available = [p for p in pieces if p.piece_id not in issued_elsewhere]
        seams = _parse_seams(case.get("seams"))
        arrangement = _solve_exact_cover(repair["repair_cells"], seams, available)
        placements = arrangement or []
        records = [list(p.record()) for p in sorted(placements, key=lambda p: p.record())]
        matches = records == case["record"]
        return {
            "case_id": case_id,
            "matches": matches,
            "expected_record": case["record"],
            "recomputed_record": records,
            "repair_cells": [[x, y] for x, y in repair["repair_cells"]],
        }
