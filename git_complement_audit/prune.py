"""Prune receipts: plan a deletion by object id, then prove what actually happened.

``git branch -D <name>`` resolves the name at the instant it runs; a census resolves it
earlier. Between the two the name can move, and then the commit deleted is not the one that
was measured. This module takes the name out of the decision: a plan is a finite map
``ref -> oid`` signed by content, a census is that map measured again, and the verdict is a
set operation over the two, read against the plan.

    gone      = dom(pre) \\ dom(post)                      # what disappeared
    planned   = dom(plan)                                  # what was authorized
    collateral = gone \\ planned                           # deleted without a warrant
    kept_alive = planned ∩ dom(post)                       # the plan did not run
    moved      = {r ∈ planned ∩ dom(post) : post(r) ≠ plan(r)}   # the name left the object

Every rule is a membership test over a finite set, so verification is O(|pre| + |post|) and
needs nothing but the two documents: no network, no write access, and no trust in whoever
ran the deletion. The plan's date is the committer date of its base commit, never the wall
clock, so one repository and one base produce the same plan bytes on any machine any day.

Two names are never planned: the base ref and the ref ``HEAD`` points at. A plan that lists
the trunk is a plan some script will carry out.
"""

from __future__ import annotations

import datetime
import fnmatch
import hashlib
import json
import pathlib

from . import __version__, engine
from .engine import ContractError

TOOL = "git-complement-audit"
SCHEMA = 1

PLAN_KIND = "prune-plan"
CENSUS_KIND = "prune-census"
VERIFY_KIND = "prune-verification"

MERGED = "MERGED"
UNMERGED = "UNMERGED"
PLAN_CLASSES = (MERGED, UNMERGED)

PROTECTED = "PROTECTED"
RECENT = "RECENT"
HELD = "UNMERGED"
NOT_COMMIT = "NOT_COMMIT"
UNDATED = "UNDATED"
TRUNK = "TRUNK"
KEPT_REASONS = (PROTECTED, RECENT, HELD, NOT_COMMIT, UNDATED, TRUNK)

DELETED = "DELETED"
NOT_DELETED = "NOT_DELETED"
MOVED = "MOVED"
COLLATERAL = "COLLATERAL"
APPEARED = "APPEARED"
OBJECT_MISSING = "OBJECT_MISSING"
VERDICTS = (DELETED, NOT_DELETED, MOVED, COLLATERAL, APPEARED, OBJECT_MISSING)
# A verdict that fails the run. `DELETED` is the plan being carried out and `APPEARED` is a
# ref created after the plan, which is neither a success nor a warrant: nine agents share one
# repository, so the ref universe is never closed in time.
FAILING = (NOT_DELETED, MOVED, COLLATERAL, OBJECT_MISSING)

DEFAULT_PREFIXES = ("refs/heads/",)
DEFAULT_OLDER_THAN_DAYS = 30

PRESENT = "present"
ABSENT = "absent"


def canonical(document: dict) -> bytes:
    """The bytes a signature covers: content and types, independent of formatting."""
    body = {key: value for key, value in document.items() if key != "body_sha256"}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sign(document: dict) -> dict:
    signed = dict(document)
    signed["body_sha256"] = hashlib.sha256(canonical(document)).hexdigest()
    return signed


def load(path, kind: str) -> dict:
    """Read a signed document and refuse it unless its body still hashes to its signature."""
    source = pathlib.Path(path).expanduser()
    try:
        text = source.read_text(encoding="utf-8")
    except OSError as error:
        raise ContractError("cannot read %s: %s" % (source, error.strerror or error))
    try:
        document = json.loads(text)
    except ValueError as error:
        raise ContractError("%s is not JSON: %s" % (source, error))
    if not isinstance(document, dict):
        raise ContractError("%s is not a %s document" % (source, kind))
    if document.get("kind") != kind:
        raise ContractError("%s is a %r document, expected %r" % (source, document.get("kind"), kind))
    declared = document.get("body_sha256")
    actual = sign(document)["body_sha256"]
    if declared != actual:
        raise ContractError(
            "TAMPERED %s: body hashes to %s, the document declares %s" % (source, actual[:16], str(declared)[:16])
        )
    return document


def _now_iso(seconds: int) -> str:
    return datetime.datetime.fromtimestamp(seconds, tz=datetime.timezone.utc).strftime("%Y-%m-%d")


def _base_commit(repo, base: str | None) -> tuple[str, str]:
    """(ref name, commit id) of the declared base; HEAD when none is named."""
    name = (base or "").strip() or "HEAD"
    oid = engine.git_maybe(repo, "rev-parse", "--verify", "%s^{commit}" % name)
    if not oid:
        raise ContractError("base %r does not resolve to a commit" % name)
    oid = oid.strip()
    if name == "HEAD":
        symbolic = (engine.git_maybe(repo, "symbolic-ref", "-q", "HEAD") or "").strip()
        name = symbolic or "HEAD"
    return name, oid


def merged_ids(repo, base_oid: str) -> set[str]:
    """The object ids of every ref whose tip is reachable from the base, in one walk.

    Asking git once per ref with `merge-base --is-ancestor` is a subprocess per branch; the
    native `for-each-ref --merged` answers the same question for the whole census.
    """
    out = engine.git(
        repo, "for-each-ref", "--format=%(refname)%00%(objectname)", "--merged=" + base_oid
    )
    merged = set()
    for line in out.splitlines():
        parts = line.split("\0")
        if len(parts) == 2 and parts[1]:
            merged.add(parts[1])
    return merged


def _scoped_rows(repo, prefixes) -> list[tuple[str, str, str, str, str, str]]:
    wanted = tuple(prefixes) or DEFAULT_PREFIXES
    return [row for row in engine.ref_census(repo) if row[0].startswith(wanted)]


def plan(
    repo,
    base: str | None = None,
    older_than_days: int = DEFAULT_OLDER_THAN_DAYS,
    keep=(),
    prefixes=(),
    include_unmerged: bool = False,
) -> dict:
    """A signed map of the refs a caller may delete, each with the object it holds now."""
    if older_than_days < 0:
        raise ContractError("--older-than takes a day count, got %d" % older_than_days)
    base_ref, base_oid = _base_commit(repo, base)
    as_of = engine.commit_date(repo, base_oid)
    if as_of is None:
        raise ContractError("base %s has no committer date" % base_oid)
    merged = merged_ids(repo, base_oid)
    patterns = tuple(keep)
    # The trunk is never planned: the base and the ref HEAD points at are the two names a
    # caller cannot mean to delete, and a plan that lists them invites a script to carry it out.
    symbolic = (engine.git_maybe(repo, "symbolic-ref", "-q", "HEAD") or "").strip()
    trunk = {name for name in (base_ref, symbolic) if name.startswith("refs/")}

    planned, kept = [], []
    for name, kind, oid, _, stamp, _ in _scoped_rows(repo, prefixes):
        row = {"ref": name, "oid": oid}
        if kind != "commit" or not oid:
            kept.append(dict(row, reason=NOT_COMMIT))
            continue
        if not stamp.isdigit():
            kept.append(dict(row, reason=UNDATED))
            continue
        age_days = (as_of - int(stamp)) // 86400
        row["age_days"] = age_days
        if name in trunk:
            kept.append(dict(row, reason=TRUNK))
            continue
        if any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns):
            kept.append(dict(row, reason=PROTECTED))
            continue
        is_merged = oid in merged
        if not is_merged and not include_unmerged:
            kept.append(dict(row, reason=HELD))
            continue
        if age_days < older_than_days:
            kept.append(dict(row, reason=RECENT))
            continue
        planned.append(dict(row, class_=MERGED if is_merged else UNMERGED))

    planned.sort(key=lambda row: row["ref"])
    kept.sort(key=lambda row: row["ref"])
    rows = [{"ref": row["ref"], "oid": row["oid"], "class": row.pop("class_"), "age_days": row["age_days"]}
            for row in planned]
    head = (engine.git_maybe(repo, "rev-parse", "HEAD") or "").strip()
    document = {
        "schema": SCHEMA,
        "kind": PLAN_KIND,
        "tool": TOOL,
        "version": __version__,
        "repo": {"head": head, "object_format": engine.object_format(repo)},
        "base": {"ref": base_ref, "oid": base_oid},
        "as_of": as_of,
        "scope": {
            "ref_prefixes": list(tuple(prefixes) or DEFAULT_PREFIXES),
            "older_than_days": int(older_than_days),
            "include_unmerged": bool(include_unmerged),
            "keep": list(patterns),
        },
        "plan": rows,
        "kept": kept,
        "counts": {"scoped": len(rows) + len(kept), "planned": len(rows), "kept": len(kept)},
    }
    return sign(document)


def census(repo, plan_document: dict) -> dict:
    """Measure the scoped refs again and probe the object database for every planned id."""
    prefixes = tuple(plan_document["scope"]["ref_prefixes"])
    refs = [{"ref": row[0], "oid": row[2]} for row in _scoped_rows(repo, prefixes) if row[1] == "commit"]
    refs.sort(key=lambda row: row["ref"])
    wanted = {row["oid"] for row in plan_document["plan"]} | {row["oid"] for row in refs}
    types = engine._object_types(repo, sorted(wanted))
    objects = {oid: (PRESENT if oid in types else ABSENT) for oid in sorted(wanted)}
    head = (engine.git_maybe(repo, "rev-parse", "HEAD") or "").strip()
    document = {
        "schema": SCHEMA,
        "kind": CENSUS_KIND,
        "tool": TOOL,
        "version": __version__,
        "repo": {"head": head, "object_format": engine.object_format(repo)},
        "base": plan_document["base"],
        "plan_sha256": plan_document["body_sha256"],
        "scope": {"ref_prefixes": list(prefixes)},
        "refs": refs,
        "objects": objects,
        "counts": {
            "refs": len(refs),
            "objects": len(objects),
            "present": sum(1 for state in objects.values() if state == PRESENT),
            "absent": sum(1 for state in objects.values() if state == ABSENT),
        },
    }
    return sign(document)


def verify(plan_document: dict, census_document: dict) -> dict:
    """Rule on a plan from two documents: what disappeared, what moved, what was collateral."""
    if census_document["plan_sha256"] != plan_document["body_sha256"]:
        raise ContractError(
            "the census certifies plan %s, not %s: two documents, two subjects"
            % (str(census_document["plan_sha256"])[:16], plan_document["body_sha256"][:16])
        )
    planned = {row["ref"]: row["oid"] for row in plan_document["plan"]}
    pre = dict(planned)
    # A ref that is not a commit tip is outside the census universe: counting it here would
    # report a deletion no probe ever measured, forever, so it does not enter the pre-state.
    pre.update({row["ref"]: row["oid"] for row in plan_document["kept"] if row.get("reason") != NOT_COMMIT})
    post = {row["ref"]: row["oid"] for row in census_document["refs"]}
    objects = census_document["objects"]
    unprobed = sorted(oid for oid in planned.values() if oid not in objects)
    if unprobed:
        raise ContractError(
            "the census does not certify %d planned object(s), first %s: a probe that did not run is not a pass"
            % (len(unprobed), unprobed[0][:12])
        )

    rows = []
    for ref in sorted(planned):
        oid = planned[ref]
        if ref not in post:
            state = OBJECT_MISSING if objects[oid] == ABSENT else DELETED
            rows.append({"ref": ref, "verdict": state, "oid_planned": oid, "oid_now": None})
        elif post[ref] == oid:
            rows.append({"ref": ref, "verdict": NOT_DELETED, "oid_planned": oid, "oid_now": post[ref]})
        else:
            rows.append({"ref": ref, "verdict": MOVED, "oid_planned": oid, "oid_now": post[ref]})
    for ref in sorted(pre):
        if ref in planned or ref in post:
            continue
        rows.append({"ref": ref, "verdict": COLLATERAL, "oid_planned": pre[ref], "oid_now": None})
    for ref in sorted(post):
        if ref not in pre:
            rows.append({"ref": ref, "verdict": APPEARED, "oid_planned": None, "oid_now": post[ref]})
    rows.sort(key=lambda row: (VERDICTS.index(row["verdict"]), row["ref"]))

    counts = {verdict: sum(1 for row in rows if row["verdict"] == verdict) for verdict in VERDICTS}
    counts["rows"] = len(rows)
    failing = [row for row in rows if row["verdict"] in FAILING]
    return {
        "schema": SCHEMA,
        "kind": VERIFY_KIND,
        "tool": TOOL,
        "version": __version__,
        "plan": {"base": plan_document["base"], "body_sha256": plan_document["body_sha256"]},
        "census": {"body_sha256": census_document["body_sha256"], "base": census_document["base"]},
        "base_drift": census_document["base"]["oid"] != plan_document["base"]["oid"],
        "ok": not failing,
        "counts": counts,
        "rows": rows,
    }


def render_plan(document: dict) -> str:
    scope, counts, base = document["scope"], document["counts"], document["base"]
    lines = [
        "PLAN      base=%s@%s as-of=%s object-format=%s"
        % (base["ref"], base["oid"][:12], _now_iso(document["as_of"]), document["repo"]["object_format"]),
        "SCOPE     ref-prefixes=%s older-than-days=%d include-unmerged=%s keep=%s"
        % (
            ",".join(scope["ref_prefixes"]),
            scope["older_than_days"],
            "yes" if scope["include_unmerged"] else "no",
            ",".join(scope["keep"]) or "-",
        ),
        "PLANNED   %d of %d scoped ref(s) · %d kept"
        % (counts["planned"], counts["scoped"], counts["kept"]),
    ]
    for row in document["plan"]:
        lines.append(
            "RULING    %-8s %s oid=%s age=%dd" % (row["class"], row["ref"], row["oid"][:12], row["age_days"])
        )
    for row in document["kept"]:
        lines.append("KEPT      %-9s %s oid=%s" % (row["reason"], row["ref"], row["oid"][:12]))
    lines.append("RECEIPT   plan-sha256=%s" % document["body_sha256"][:16])
    return "\n".join(lines)


def render_census(document: dict) -> str:
    counts = document["counts"]
    lines = [
        "CENSUS    plan-sha256=%s refs=%d objects=%d present=%d absent=%d"
        % (
            document["plan_sha256"][:16],
            counts["refs"],
            counts["objects"],
            counts["present"],
            counts["absent"],
        ),
        "SCOPE     ref-prefixes=%s" % ",".join(document["scope"]["ref_prefixes"]),
    ]
    return "\n".join(lines)


def render_verification(report: dict) -> str:
    counts = report["counts"]
    lines = [
        "VERDICT   %s · %s"
        % (
            "ok" if report["ok"] else "NOT OK",
            " ".join("%s=%d" % (verdict.lower().replace("_", "-"), counts[verdict]) for verdict in VERDICTS),
        ),
        "PLAN      base=%s@%s sha256=%s"
        % (
            report["plan"]["base"]["ref"],
            report["plan"]["base"]["oid"][:12],
            report["plan"]["body_sha256"][:16],
        ),
        "CENSUS    sha256=%s base-drift=%s"
        % (report["census"]["body_sha256"][:16], "yes" if report["base_drift"] else "no"),
    ]
    for row in report["rows"]:
        if row["verdict"] in (MOVED,):
            detail = "planned=%s now=%s" % (row["oid_planned"][:12], row["oid_now"][:12])
        elif row["oid_now"] is None:
            detail = "oid=%s" % row["oid_planned"][:12]
        else:
            detail = "oid=%s" % row["oid_now"][:12]
        lines.append("RULING    %-14s %s %s" % (row["verdict"], row["ref"], detail))
    return "\n".join(lines)
