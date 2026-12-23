"""Command-line interface for independent Agent evaluation."""

import argparse
import json
from pathlib import Path

from .schema import Case, load_dataset


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    schema = commands.add_parser("schema", help="print the JSON Schema")
    schema.add_argument("--output", type=Path)
    validate = commands.add_parser("validate", help="validate a JSONL dataset without running")
    validate.add_argument("dataset", type=Path)
    run_parser = commands.add_parser("run", help="evaluate cases using a real configured model")
    run_parser.add_argument("dataset", type=Path)
    run_parser.add_argument("--config", required=True, type=Path)
    run_parser.add_argument("--category", choices=["redundancy", "risk", "recovery"])
    run_parser.add_argument("--case-id", action="append")
    run_parser.add_argument("--repeat", type=int)
    run_parser.add_argument(
        "--jobs", type=int, default=1, help="concurrent isolated experiments (1-4)"
    )
    run_parser.add_argument("--output-dir", type=Path, default=Path("eval-runs"))
    args = parser.parse_args()
    if args.command == "schema":
        content = json.dumps(Case.model_json_schema(), ensure_ascii=False, indent=2) + "\n"
        if args.output:
            args.output.write_text(content, encoding="utf-8")
        else:
            print(content, end="")
        return 0
    try:
        cases = load_dataset(args.dataset)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if args.command == "validate":
        print(f"Validated {len(cases)} case(s)")
        return 0
    if args.repeat is not None and not 1 <= args.repeat <= 100:
        parser.error("--repeat must be between 1 and 100")
    if not 1 <= args.jobs <= 4:
        parser.error("--jobs must be between 1 and 4")
    if not args.config.is_file():
        parser.error("--config must point to an existing Coder configuration file")
    requested = set(args.case_id or [])
    if requested - {c.case_id for c in cases}:
        parser.error(f"Unknown case IDs: {sorted(requested - {c.case_id for c in cases})}")
    cases = [
        c
        for c in cases
        if (not requested or c.case_id in requested)
        and (not args.category or c.category == args.category)
    ]
    if not cases:
        parser.error("No cases selected. The formal dataset placeholder is intentionally empty.")
    from .runner import run

    output, report = run(
        cases, args.dataset, args.config, args.output_dir, args.repeat, jobs=args.jobs
    )
    print(output / "report.json")
    print(output / "summary.md")
    return int(any(row["status"] != "passed" for row in report["cases"]))


if __name__ == "__main__":
    raise SystemExit(main())
