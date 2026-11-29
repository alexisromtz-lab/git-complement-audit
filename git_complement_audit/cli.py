"""Command line: one audit, one verdict, three exit codes."""

from __future__ import annotations

import argparse
import datetime
import json
import pathlib
import sys

from . import __version__, engine, prune
from .engine import ContractError
from .selfcheck import run as run_self_test

RC_CLEAN = 0
RC_FINDINGS = 1
RC_CONTRACT = 2


def _as_of(text: str) -> int:
    """Reference date for the age strata: unix seconds, YYYY-MM-DD or ISO 8601.

    A date without a zone is read as UTC, not as local time: the strata must not change
    with the timezone of whoever runs the audit.
    """
    value = (text or "").strip()
    if value.isdigit():
        return int(value)
    moment = None
    try:
        moment = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            moment = datetime.datetime.strptime(value, "%Y-%m-%d")
        except ValueError:
            moment = None
    if moment is None:
        raise argparse.ArgumentTypeError(
            "expected unix seconds, YYYY-MM-DD or ISO 8601, got %r" % text
        )
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    return int(moment.timestamp())


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="git-complement-audit",
        description=(
            "Audit every path Git keeps outside HEAD — branches, stashes, notes, hidden refs "
            "and detached worktrees — before 'git worktree prune' or 'git gc --prune' "
            "destroys it."
        ),
        epilog=(
            "exit codes: 0 no finding · 1 orphaned code, secret risk, history credential, "
            "or a prune plan not honored · 2 invalid repository or arguments"
        ),
    )
    parser.add_argument("repo", nargs="?", default=".", help="repository to audit (default: .)")
    parser.add_argument("--json", action="store_true", help="machine-readable report on stdout")
    parser.add_argument("--rescue-dir", metavar="PATH", help="copy rescuable blobs outside the object database")
    parser.add_argument("--receipt", metavar="PATH", help="write a deterministic pre-GC receipt")
    parser.add_argument(
        "--unreachable",
        action="store_true",
        help="also scan objects no ref reaches (slower; finds dropped stashes and dangling blobs)",
    )
    parser.add_argument(
        "--scan-history",
        dest="scan_history",
        action="store_true",
        help=(
            "read the blobs outside HEAD that no path row names — their path still exists in "
            "HEAD, or another blob took it — and report the ones that look secret"
        ),
    )
    parser.add_argument(
        "--no-worktrees",
        dest="worktrees",
        action="store_false",
        help="ignore detached worktree HEADs",
    )
    parser.add_argument(
        "--ref-tips",
        metavar="N",
        type=int,
        default=engine.MAX_TIP_LISTINGS,
        help="list every path of each ref tip while tips <= N (default: %d)" % engine.MAX_TIP_LISTINGS,
    )
    parser.add_argument(
        "--exclude-ref",
        metavar="GLOB",
        dest="exclude_refs",
        action="append",
        default=[],
        help=(
            "leave out refs matching GLOB, e.g. 'refs/agents/*' — repeatable; noise is dropped "
            "but their secret findings are kept and declared in scope"
        ),
    )
    parser.add_argument(
        "--allow-excluded-secrets",
        dest="allow_excluded_secrets",
        action="store_true",
        help="with --exclude-ref, also drop secret findings from those refs (declared in scope)",
    )
    parser.add_argument(
        "--ignore-file",
        metavar="PATH",
        dest="ignore_file",
        help=(
            "exemption file of declared blob ids to exempt from secret gates "
            "(default: .git-complement-audit-ignore at the repository root, if present)"
        ),
    )
    parser.add_argument(
        "--as-of",
        metavar="DATE",
        dest="as_of",
        type=_as_of,
        help=(
            "date the age strata against DATE (unix seconds, YYYY-MM-DD or ISO 8601); "
            "default: the committer date of HEAD, so two runs over one tree agree"
        ),
    )
    prune_group = parser.add_argument_group(
        "prune receipts",
        "Plan a ref deletion by object id and prove afterwards that only the planned refs "
        "disappeared. Reads only; --prune-plan and --prune-census write the document you name.",
    )
    prune_group.add_argument(
        "--prune-plan",
        metavar="PATH",
        dest="prune_plan",
        help="write a signed plan of the refs a caller may delete, keyed by object id, and exit",
    )
    prune_group.add_argument(
        "--prune-census",
        metavar="PATH",
        dest="prune_census",
        help="write the post-prune census that certifies --plan, and exit",
    )
    prune_group.add_argument(
        "--plan",
        metavar="PATH",
        help="the plan document to certify (--prune-census) or to verify (--verify-prune)",
    )
    prune_group.add_argument(
        "--verify-prune",
        action="store_true",
        help=(
            "verify a plan: every planned ref gone by object id, nothing else gone, and no "
            "planned object destroyed"
        ),
    )
    prune_group.add_argument(
        "--census",
        metavar="PATH",
        help="verify against this census document instead of measuring the repository",
    )
    prune_group.add_argument(
        "--base", metavar="REF", help="base for the MERGED class and the plan's date (default: HEAD)"
    )
    prune_group.add_argument(
        "--older-than",
        metavar="DAYS",
        type=int,
        default=prune.DEFAULT_OLDER_THAN_DAYS,
        help="plan only refs at least DAYS old (default: %d)" % prune.DEFAULT_OLDER_THAN_DAYS,
    )
    prune_group.add_argument(
        "--keep",
        metavar="GLOB",
        action="append",
        default=[],
        help="never plan a ref matching GLOB, e.g. 'refs/heads/release-*' -- repeatable",
    )
    prune_group.add_argument(
        "--ref-prefix",
        metavar="PREFIX",
        dest="ref_prefixes",
        action="append",
        default=[],
        help="scope of the plan, e.g. 'refs/agents/' -- repeatable (default: refs/heads/)",
    )
    prune_group.add_argument(
        "--include-unmerged",
        dest="include_unmerged",
        action="store_true",
        help=(
            "also plan refs whose tip is not reachable from the base, which hold history "
            "nothing else does"
        ),
    )
    parser.add_argument("--quiet", action="store_true", help="print nothing unless the contract breaks")
    parser.add_argument("--version", action="version", version="git-complement-audit " + __version__)
    parser.add_argument("--self-test", action="store_true", help="run the synthetic fixture audit and exit")
    return parser


def _write(path, document: dict) -> None:
    payload = json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    destination = pathlib.Path(path).expanduser()
    if destination.parent != pathlib.Path(""):
        destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(payload, encoding="utf-8")


def _emit(args, document: dict, render) -> None:
    if args.json:
        print(json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False))
    elif not args.quiet:
        print(render(document))


def _prune_mode(args) -> int:
    verbs = [bool(args.prune_plan), bool(args.prune_census), bool(args.verify_prune)]
    try:
        if sum(verbs) != 1:
            raise ContractError("one verb at a time: --prune-plan, --prune-census or --verify-prune")
        if args.prune_plan:
            if args.plan or args.census:
                raise ContractError("--prune-plan writes a plan; it reads neither --plan nor --census")
            document = prune.plan(
                args.repo,
                base=args.base,
                older_than_days=args.older_than,
                keep=tuple(args.keep),
                prefixes=tuple(args.ref_prefixes),
                include_unmerged=args.include_unmerged,
            )
            _write(args.prune_plan, document)
            _emit(args, document, prune.render_plan)
            return RC_CLEAN
        if not args.plan:
            raise ContractError("--prune-census and --verify-prune need --plan")
        plan_document = prune.load(args.plan, prune.PLAN_KIND)
        if args.prune_census:
            if args.census:
                raise ContractError("--prune-census writes a census; it does not read one")
            document = prune.census(args.repo, plan_document)
            _write(args.prune_census, document)
            _emit(args, document, prune.render_census)
            return RC_CLEAN
        if args.census:
            census_document = prune.load(args.census, prune.CENSUS_KIND)
        else:
            census_document = prune.census(args.repo, plan_document)
        report = prune.verify(plan_document, census_document)
    except ContractError as error:
        print("CONTRACT %s" % error, file=sys.stderr)
        return RC_CONTRACT
    _emit(args, report, prune.render_verification)
    return RC_CLEAN if report["ok"] else RC_FINDINGS


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    if args.self_test:
        return run_self_test()
    if args.prune_plan or args.prune_census or args.verify_prune:
        return _prune_mode(args)
    try:
        report = engine.audit(
            args.repo,
            include_worktrees=args.worktrees,
            include_unreachable=args.unreachable,
            max_tip_listings=args.ref_tips,
            exclude_refs=tuple(args.exclude_refs),
            allow_excluded_secrets=args.allow_excluded_secrets,
            scan_history=args.scan_history,
            ignore_file=args.ignore_file,
            as_of=args.as_of,
        )
        if args.rescue_dir:
            rows = engine.rescue(args.repo, report, args.rescue_dir)
            report["rescue"] = {"dir": str(args.rescue_dir), "written": len(rows)}
        if args.receipt:
            digest = engine.receipt(args.repo, report, args.receipt)
            report["receipt"] = {"path": str(args.receipt), "sha256": digest}
    except ContractError as error:
        print("CONTRACT %s" % error, file=sys.stderr)
        return RC_CONTRACT

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False))
    elif not args.quiet:
        print(engine.render(report))
    return RC_FINDINGS if engine.has_failure(report) else RC_CLEAN
