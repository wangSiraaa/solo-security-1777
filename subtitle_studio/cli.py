from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from .errors import StaleAdmissionError, StudioError
from .studio import FontStudio


def _studio(args: argparse.Namespace) -> FontStudio:
    store = getattr(args, "store", None) or ".subtitle_studio"
    return FontStudio(store_dir=store)


def _print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def cmd_import(args: argparse.Namespace) -> int:
    studio = _studio(args)
    receipt = studio.import_path(args.package)
    if args.format == "json":
        _print_json(receipt)
    else:
        print(f"imported {receipt['package_id']} ({receipt['name']} {receipt['version']})")
        print(f"  hash: {receipt['content_hash']}")
        print(f"  admission: {receipt['admission_id']}")
        print(f"  classic whole-glyph set ({receipt['classic_glyph_count']}): {''.join(receipt['classic_glyphs'])}")
        if receipt["rejected"]:
            print(f"  not classically admitted: {', '.join(receipt['rejected'])}")
        print(f"  store: {Path(args.store or '.subtitle_studio').resolve()}")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    studio = _studio(args)
    rows = studio.list_packages()
    if args.format == "json":
        _print_json(rows)
    else:
        for row in rows:
            print(f"{row['package_id']}\t{row['content_hash'][:12]}\t{row['admission_id']}")
        if not rows:
            print("(no imported packages)")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    studio = _studio(args)
    try:
        result = studio.verify_admission(args.admission_id)
    except StaleAdmissionError as exc:
        payload = {"valid": False, "error": "stale", "message": str(exc)}
        if args.format == "json":
            _print_json(payload)
        else:
            print(f"STALE: {exc}")
        return 3
    if args.format == "json":
        _print_json(result)
    else:
        print(f"valid admission {result['admission_id']} for {result['package_id']}@{result['content_hash'][:12]}")
    return 0


def cmd_analyze(args: argparse.Namespace) -> int:
    studio = _studio(args)
    report = studio.analyze(args.package_id)
    if args.format == "json":
        _print_json(report)
    else:
        print(f"package {report['package_id']}@{report['content_hash'][:12]}")
        print(f"admission {report['admission_id']}")
        print(f"classic glyphs: {''.join(report['classic_glyphs'])}")
        if report["cyclic_primitives"]:
            print(f"cyclic/tainted primitives: {', '.join(report['cyclic_primitives'])}")
        for char, glyph in report["glyphs"].items():
            bound = glyph["bound"]
            if bound["finite"]:
                print(f"  {char}: work<={bound['work']}, cells<={bound['cell_writes']}, reasons={glyph['reasons']}")
            else:
                print(f"  {char}: infinite/cyclic, reasons={glyph['reasons']}")
    return 0


def cmd_promises(args: argparse.Namespace) -> int:
    studio = _studio(args)
    result = studio.promised_chars(
        args.package_id,
        font_size=args.font_size,
        line_width=args.line_width,
        mode=args.mode,
    )
    if args.format == "json":
        _print_json(result)
    else:
        print(f"{args.mode} promises for {args.package_id} at font_size={args.font_size}, line_width={args.line_width}")
        print("".join(result["promised_chars"]))
        print(result["source"])
    return 0


def cmd_lock(args: argparse.Namespace) -> int:
    studio = _studio(args)
    lock = studio.lock_layout(
        args.text,
        package_id=args.package_id,
        font_size=args.font_size,
        line_width=args.line_width,
        mode=args.mode,
        canvas_width=args.canvas_width,
        canvas_height=args.canvas_height,
        work_budget=args.work_budget,
        cell_budget=args.cell_budget,
    )
    if args.format == "json":
        _print_json(lock)
    else:
        print(f"locked: {lock['lock_id']}")
        print(f"promise: {lock['promise']}")
        print(lock["canvas"]["unicode"])
        for glyph in lock["glyph_results"]:
            if glyph["outcome"] != "committed":
                print(
                    f"  {glyph['requested_char']} -> {glyph['rendered_char']} "
                    f"({glyph['outcome']})"
                )
        print(f"read back with: python -m subtitle_studio canvas {lock['lock_id']}")
    return 0


def cmd_canvas(args: argparse.Namespace) -> int:
    studio = _studio(args)
    readback = studio.read_canvas(args.lock_id)
    if args.format == "json":
        _print_json(readback.to_dict())
    else:
        print(f"lock {readback.lock_id}  canvas {readback.width}x{readback.height}  filled={readback.filled_cells}")
        print(readback.unicode_art)
        if args.matrix:
            _print_json(readback.matrix)
    return 0


def cmd_cut_classic(args: argparse.Namespace) -> int:
    studio = _studio(args)
    chars = list(args.chars) if args.chars else None
    cut = studio.classic_cut(args.package_id, chars=chars, out_path=args.output)
    if args.format == "json":
        _print_json(cut if not args.output else {"output": str(Path(args.output).resolve()), "id": cut["id"], "glyphs": list(cut["glyphs"])})
    else:
        print(f"wrote classic cut to {Path(args.output).resolve()}")
        print(f"  id: {cut['id']}")
        print(f"  guaranteed glyphs: {''.join(cut['glyphs'])}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    from .server import run_server

    run_server(host=args.host, port=args.port, store_dir=args.store or ".subtitle_studio")
    return 0


def _parse_cell_list(values: list[str] | None) -> list[list[int]]:
    cells: list[list[int]] = []
    for value in values or []:
        for piece in value.replace(";", " ").split():
            if not piece:
                continue
            try:
                x_str, y_str = piece.split(",")
                cells.append([int(x_str), int(y_str)])
            except ValueError as exc:
                raise ValueError(f"expected cell as x,y: {piece!r}") from exc
    return cells


def _parse_edge_flags(values: list[str] | None) -> list[dict[str, list[int]]]:
    edges: list[dict[str, list[int]]] = []
    for value in values or []:
        try:
            left, right = value.split(":")
            ax, ay = (int(v) for v in left.split(","))
            bx, by = (int(v) for v in right.split(","))
        except ValueError as exc:
            raise ValueError(f"expected edge as x,y:x,y: {value!r}") from exc
        edges.append({"a": [ax, ay], "b": [bx, by]})
    return edges


def _load_json_arg(value: str) -> Any:
    path = Path(value)
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return json.loads(value)


def cmd_inspect(args: argparse.Namespace) -> int:
    studio = _studio(args)
    damaged = _parse_cell_list(args.damaged)
    inspection = studio.mounting().seal_inspection(
        args.lock_id, damaged, inspection_id=args.inspection_id
    )
    if args.format == "json":
        _print_json(inspection)
    else:
        cells = " ".join(f"{c[0]},{c[1]}" for c in inspection["damaged"])
        print(f"sealed inspection: {inspection['inspection_id']}")
        print(f"  lock: {inspection['lock_id']}")
        print(f"  canvas hash: {inspection['canvas_hash'][:12]}")
        print(f"  damaged ({len(inspection['damaged'])}): {cells}")
    return 0


def cmd_box(args: argparse.Namespace) -> int:
    studio = _studio(args)
    raw = _load_json_arg(args.source)
    if args.complete:
        if isinstance(raw, dict):
            raw = dict(raw, declared_complete=True)
        else:
            raw = {"pieces": raw, "declared_complete": True}
    box = studio.mounting().save_box(raw, box_id=args.box_id)
    if args.format == "json":
        _print_json(box)
    else:
        h = sum(1 for p in box["pieces"] if p["orientation"] == "H")
        v = sum(1 for p in box["pieces"] if p["orientation"] == "V")
        print(f"saved box: {box['box_id']}")
        print(f"  pieces: {len(box['pieces'])} (H={h}, V={v})")
        print(f"  declared_complete: {box['declared_complete']}")
        print(f"  ids: {' '.join(p['piece_id'] for p in box['pieces'])}")
    return 0


def cmd_plan_case(args: argparse.Namespace) -> int:
    studio = _studio(args)
    bench = studio.mounting()
    box = bench.get_box(args.box) if args.box else _load_json_arg(args.box_file)
    seams: dict[str, Any] = {}
    if args.seams:
        seams = _load_json_arg(args.seams)
    forbid = _parse_edge_flags(args.forbid)
    allow = _parse_edge_flags(args.allow)
    if forbid:
        seams = dict(seams, forbidden=list(seams.get("forbidden", [])) + forbid)
    if allow:
        seams = dict(seams, allowed=list(seams.get("allowed", [])) + allow)
    declared = True if args.complete else None
    case = bench.plan_case(
        args.lock_id,
        args.inspection_id,
        box,
        seams,
        case_id=args.case_id,
        declared_complete=declared,
    )
    if args.format == "json":
        _print_json(case)
    else:
        print(f"sealed case: {case['case_id']}")
        print(f"  status: {case['status']} ({case['status_label']})")
        print(f"  reasons: {', '.join(case['reasons'])}")
        print(f"  repair cells ({len(case['repair_cells'])}): {case['repair_cells']}")
        print(f"  geometry_tileable: {case['geometry_feasible']}")
        if case["record"]:
            print("  placement ledger (row, col, piece):")
            for row, col, pid in case["record"]:
                print(f"    ({row},{col}) {pid}")
            print(f"  used: {' '.join(case['used_pieces'])}")
        print(f"  unused: {' '.join(case['unused_pieces']) or '(none)'}")
        print(f"open the retained diagram with: open-case {case['case_id']}")
    return 0


def cmd_open_case(args: argparse.Namespace) -> int:
    studio = _studio(args)
    opened = studio.mounting().open_case(args.case_id)
    if args.format == "json":
        _print_json(opened)
    else:
        print(f"case {opened['case_id']}  status={opened['status']} ({opened['status_label']})")
        print(opened["diagram"])
        if opened["legend"]:
            print("legend:", ", ".join(f"{k}={v}" for k, v in opened["legend"].items()))
    return 0


def cmd_explain(args: argparse.Namespace) -> int:
    studio = _studio(args)
    candidate: dict[str, Any]
    if args.cells:
        cells = _parse_cell_list(args.cells)
        if len(cells) != 2:
            raise ValueError("--cells needs exactly two x,y pairs")
        candidate = {"cells": cells}
    elif args.x is not None and args.y is not None:
        candidate = {"orientation": args.orientation, "x": args.x, "y": args.y}
    else:
        raise ValueError("give either --cells 'x,y x,y' or --x/--y/--orientation")
    if args.piece:
        candidate["piece_id"] = args.piece
    result = studio.mounting().explain_case_candidate(args.case_id, candidate)
    if args.format == "json":
        _print_json(result)
    else:
        print(f"candidate {result['piece_id'] or '(unnamed)'} at {result['cells']}: {result['summary']}")
        if result["problems"]:
            print(f"  problems: {', '.join(result['problems'])}")
    return 0


def cmd_issue_case(args: argparse.Namespace) -> int:
    studio = _studio(args)
    result = studio.mounting().issue_case(args.case_id)
    if args.format == "json":
        _print_json(result)
    else:
        print(f"issued case {result['case_id']} ({result['status_label']})")
        print(f"  pieces: {' '.join(result['issued_piece_ids'])}")
        print(f"  unused: {' '.join(result['unused_pieces']) or '(none)'}")
    return 0


def cmd_verify_case(args: argparse.Namespace) -> int:
    studio = _studio(args)
    result = studio.mounting().verify_case(args.case_id)
    if args.format == "json":
        _print_json(result)
    else:
        print(f"case {result['case_id']}: {'MATCH' if result['matches'] else 'MISMATCH'}")
        if not result["matches"]:
            print(f"  expected: {result['expected_record']}")
            print(f"  recomputed: {result['recomputed_record']}")
    return 0 if result["matches"] else 4


def cmd_list_cases(args: argparse.Namespace) -> int:
    studio = _studio(args)
    cases = studio.mounting().list_cases()
    if args.format == "json":
        _print_json(cases)
    else:
        for case in cases:
            print(
                f"{case['case_id']}\t{case['status']}({case['status_label']})\t"
                f"cells={len(case['repair_cells'])}\tused={','.join(case['used_pieces'])}"
            )
        if not cases:
            print("(no sealed cases)")
    return 0


def cmd_selftest(args: argparse.Namespace) -> int:
    from .acceptance import run_acceptance

    result = run_acceptance(verbose=not args.quiet)
    if args.format == "json":
        _print_json(result)
    return 0 if result["ok"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m subtitle_studio",
        description="Restricted declarative font importer and local grid subtitle machine.",
    )
    parser.add_argument("--store", default=".subtitle_studio", help="JSON lock/store directory")
    common = argparse.ArgumentParser(add_help=False)
    # SUPPRESS keeps a global --store before the subcommand from being reset.
    common.add_argument("--store", default=argparse.SUPPRESS, help="JSON lock/store directory")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_parser(name: str, **kwargs: Any) -> argparse.ArgumentParser:
        return sub.add_parser(name, parents=[common], **kwargs)

    p_import = add_parser("import", help="import and analyze a declarative package")
    p_import.add_argument("package")
    p_import.add_argument("--format", choices=["text", "json"], default="text")
    p_import.set_defaults(func=cmd_import)

    p_list = add_parser("list", help="list current package revisions")
    p_list.add_argument("--format", choices=["text", "json"], default="text")
    p_list.set_defaults(func=cmd_list)

    p_verify = add_parser("verify-admission", help="verify an admission against current revision")
    p_verify.add_argument("admission_id")
    p_verify.add_argument("--format", choices=["text", "json"], default="text")
    p_verify.set_defaults(func=cmd_verify)

    p_analyze = add_parser("analyze", help="show dependencies and static expansion bounds")
    p_analyze.add_argument("package_id")
    p_analyze.add_argument("--format", choices=["text", "json"], default="text")
    p_analyze.set_defaults(func=cmd_analyze)

    p_promises = add_parser("promises", help="list chars promised for one locked profile")
    p_promises.add_argument("package_id")
    p_promises.add_argument("--font-size", type=int, default=5)
    p_promises.add_argument("--line-width", type=int, default=16)
    p_promises.add_argument("--mode", choices=["live", "classic"], default="live")
    p_promises.add_argument("--format", choices=["text", "json"], default="text")
    p_promises.set_defaults(func=cmd_promises)

    p_lock = add_parser("lock", help="lock one layout and render its virtual canvas")
    p_lock.add_argument("text")
    p_lock.add_argument("--package", dest="package_id", default="fangyuan")
    p_lock.add_argument("--font-size", type=int, default=5)
    p_lock.add_argument("--line-width", type=int, default=16)
    p_lock.add_argument("--mode", choices=["live", "classic"], default="live")
    p_lock.add_argument("--canvas-width", type=int, default=None)
    p_lock.add_argument("--canvas-height", type=int, default=None)
    p_lock.add_argument("--work-budget", type=int, default=None)
    p_lock.add_argument("--cell-budget", type=int, default=None)
    p_lock.add_argument("--format", choices=["text", "json"], default="text")
    p_lock.set_defaults(func=cmd_lock)

    p_canvas = add_parser("canvas", help="read back a locked virtual canvas")
    p_canvas.add_argument("lock_id")
    p_canvas.add_argument("--matrix", action="store_true")
    p_canvas.add_argument("--format", choices=["text", "json"], default="text")
    p_canvas.set_defaults(func=cmd_canvas)

    p_cut = add_parser("cut-classic", help="cut statically guaranteed old-machine font pack")
    p_cut.add_argument("package_id")
    p_cut.add_argument("output")
    p_cut.add_argument("--chars", nargs="*", help="optional explicit admitted chars")
    p_cut.add_argument("--format", choices=["text", "json"], default="text")
    p_cut.set_defaults(func=cmd_cut_classic)

    p_serve = add_parser("serve", help="run local JSON HTTP API")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8765)
    p_serve.set_defaults(func=cmd_serve)

    # ---- mounting-film repair workbench ----
    p_inspect = add_parser("inspect", help="seal an actual inspection chart to a locked canvas")
    p_inspect.add_argument("lock_id")
    p_inspect.add_argument("--damaged", nargs="*", default=[], help="damaged cells as x,y")
    p_inspect.add_argument("--inspection-id", default=None)
    p_inspect.add_argument("--format", choices=["text", "json"], default="text")
    p_inspect.set_defaults(func=cmd_inspect)

    p_box = add_parser("box", help="save a numbered oriented piece box")
    p_box.add_argument("source", help="JSON file or inline JSON of the piece list")
    p_box.add_argument("--box-id", default=None)
    p_box.add_argument("--complete", action="store_true", help="declare the box complete")
    p_box.add_argument("--format", choices=["text", "json"], default="text")
    p_box.set_defaults(func=cmd_box)

    p_plan = add_parser("plan-case", help="derive repair cells and seal a placement ledger")
    p_plan.add_argument("lock_id")
    p_plan.add_argument("inspection_id")
    group = p_plan.add_mutually_exclusive_group(required=True)
    group.add_argument("--box", help="saved box id")
    group.add_argument("--box-file", help="JSON file or inline JSON of the piece list")
    p_plan.add_argument("--seams", default=None, help="JSON file or inline seams object")
    p_plan.add_argument("--forbid", nargs="*", default=[], help="forbidden edges as x,y:x,y")
    p_plan.add_argument("--allow", nargs="*", default=[], help="allowed edges as x,y:x,y")
    p_plan.add_argument("--complete", action="store_true", help="declare the box complete")
    p_plan.add_argument("--case-id", default=None)
    p_plan.add_argument("--format", choices=["text", "json"], default="text")
    p_plan.set_defaults(func=cmd_plan_case)

    p_open = add_parser("open-case", help="reopen a sealed case and render its retained diagram")
    p_open.add_argument("case_id")
    p_open.add_argument("--format", choices=["text", "json"], default="text")
    p_open.set_defaults(func=cmd_open_case)

    p_explain = add_parser("explain", help="explain whether a candidate piece is a legal placement")
    p_explain.add_argument("case_id")
    p_explain.add_argument("--cells", nargs="*", default=[], help="two cells as x,y")
    p_explain.add_argument("--orientation", choices=["H", "V", "h", "v", "horizontal", "vertical"], default="H")
    p_explain.add_argument("--x", type=int, default=None)
    p_explain.add_argument("--y", type=int, default=None)
    p_explain.add_argument("--piece", default=None)
    p_explain.add_argument("--format", choices=["text", "json"], default="text")
    p_explain.set_defaults(func=cmd_explain)

    p_issue = add_parser("issue-case", help="requisition a ready case's pieces exactly once")
    p_issue.add_argument("case_id")
    p_issue.add_argument("--format", choices=["text", "json"], default="text")
    p_issue.set_defaults(func=cmd_issue_case)

    p_verify = add_parser("verify-case", help="recompute a sealed case from lock+inspection")
    p_verify.add_argument("case_id")
    p_verify.add_argument("--format", choices=["text", "json"], default="text")
    p_verify.set_defaults(func=cmd_verify_case)

    p_cases = add_parser("cases", help="list sealed cases")
    p_cases.add_argument("--format", choices=["text", "json"], default="text")
    p_cases.set_defaults(func=cmd_list_cases)

    p_test = add_parser("selftest", aliases=["acceptance"], help="run the built-in acceptance narrative")
    p_test.add_argument("--quiet", action="store_true")
    p_test.add_argument("--format", choices=["text", "json"], default="text")
    p_test.set_defaults(func=cmd_selftest)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except StudioError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"invalid argument or profile: {exc}", file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print(f"error: file not found: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
