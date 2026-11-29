"""Hermetic fixture: builds a throwaway repository and audits it. No network, no user data.

The fixture is the only source of the numbers the README quotes, so the README cannot
drift from the instrument: ``--self-test`` recomputes them.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import tempfile

from . import engine

FIXTURE_DATE = "2026-01-01T00:00:00 +0000"
# The three refs are dated a stratum apart, so the fixture exercises all three buckets from
# one run: the detached worktree lands live (0 d), the runtime ref recent (47 d) and the
# hidden ref stale (103 d).
SIDE_DATE = "2025-09-20T00:00:00 +0000"
AGENT_DATE = "2025-11-15T00:00:00 +0000"

BASE_FILES = {
    "app.py": "print('hello')\n",
    "README.md": "# demo\n",
    "docs/guide.md": "# guide\n",
}
SIDE_FILES = {
    "app_copy.py": "print('hello')\n",  # identical blob, different path -> MOVED
    "orphan/handler.py": "def handle():\n    return 1\n",  # -> ORPHAN_CODE
    ".env": "API_TOKEN=placeholder\n",  # -> ORPHAN_SECRET_RISK
    "docs/design.md": "# design\n",  # -> ORPHAN_DOC
    "build/out.bin": "\x00\x01\x02 binary\n",  # -> RESIDUE
    # Its path still exists in HEAD, so no path row can name it: the blob is only read
    # under --scan-history, and there it -> HISTORY_SECRET_RISK.
    "README.md": "setup: %s%s\n" % ("AKIA", "IOSFODNN7EXAMPLE"),
}
WORKTREE_FILE = "scratch/agent_notes.py"
# Assembled from parts on purpose: a fixture that spells the marker out would be a copy of
# the detector's dictionary, and the two could agree while both being wrong.
DANGLING_SECRET = "-----BEGIN %s-----\nnot-a-real-key\n" % "RSA PRIVATE KEY"
AGENT_FILES = {
    "runtime/checkpoints/lost.py": "def checkpoint():\n    return 0\n",  # -> ORPHAN_CODE
    "runtime/checkpoints/.env": "AGENT_TOKEN=placeholder\n",  # -> ORPHAN_SECRET_RISK
}
EXPECTED = {
    engine.MOVED: 1,
    engine.ORPHAN_CODE: 3,
    engine.ORPHAN_SECRET_RISK: 2,
    engine.ORPHAN_DOC: 1,
    engine.RESIDUE: 1,
    engine.HISTORY_SECRET_RISK: 0,
    engine.EXEMPT_SECRET: 0,
}
UNNAMED = 1


def _commit(repo: pathlib.Path, files: dict[str, str], message: str, parent: str | None = None,
            index: pathlib.Path | None = None, date: str = FIXTURE_DATE) -> str:
    index = index or repo / ".git" / "self-test.index"
    env = {
        "GIT_INDEX_FILE": str(index),
        "GIT_AUTHOR_DATE": date,
        "GIT_COMMITTER_DATE": date,
    }
    engine.git(repo, "read-tree", "--empty", env=env)
    for path, content in sorted(files.items()):
        oid = engine.git(repo, "hash-object", "-w", "--stdin", input=content, env=env).strip()
        engine.git(repo, "update-index", "--add", "--cacheinfo", "100644,%s,%s" % (oid, path), env=env)
    tree = engine.git(repo, "write-tree", env=env).strip()
    args = ["commit-tree", tree, "-m", message]
    if parent:
        args += ["-p", parent]
    return engine.git(repo, *args, env=env).strip()


def _init(repo: pathlib.Path) -> str:
    repo.mkdir(parents=True)
    engine.git(repo, "init", "-q", "-b", "main")
    engine.git(repo, "config", "user.email", "self-test@example.invalid")
    engine.git(repo, "config", "user.name", "git-complement-audit self-test")
    commit = _commit(repo, BASE_FILES, "base")
    engine.git(repo, "update-ref", "refs/heads/main", commit)
    engine.git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
    return commit

def _prune_fixture(path: pathlib.Path) -> dict:
    """A repository with the three prune classes: merged-and-old, merged-and-recent, unmerged."""
    head = _init(path)
    old = _commit(path, {"old.txt": "old work\n"}, "old merged work", parent=head, date=SIDE_DATE)
    recent = _commit(path, {"recent.txt": "recent work\n"}, "recent merged work", parent=old,
                     date="2025-12-15T00:00:00 +0000")
    tip = _commit(path, {"main.txt": "main\n"}, "main moves", parent=recent, date=FIXTURE_DATE)
    side = _commit(path, {"side.txt": "side work\n"}, "unmerged work", parent=old, date=SIDE_DATE)
    engine.git(path, "update-ref", "refs/heads/main", tip)
    engine.git(path, "update-ref", "refs/heads/old-merged", old)
    engine.git(path, "update-ref", "refs/heads/recent-merged", recent)
    engine.git(path, "update-ref", "refs/heads/unmerged", side)
    return {"repo": path, "old": old, "recent": recent, "tip": tip, "side": side}


def run() -> int:
    from . import cli

    checks: list[str] = []
    failures: list[str] = []

    def check(label: str, condition: bool) -> None:
        checks.append(label)
        if not condition:
            failures.append(label)

    with tempfile.TemporaryDirectory() as box:
        base = pathlib.Path(box)
        repo = base / "repo"
        head = _init(repo)

        side = _commit(repo, SIDE_FILES, "hidden ref work", parent=head, date=SIDE_DATE)
        engine.git(repo, "update-ref", "refs/custom/hidden", side)

        agent = _commit(repo, AGENT_FILES, "runtime checkpoint", parent=head, date=AGENT_DATE)
        engine.git(repo, "update-ref", "refs/agents/turn/1", agent)

        worktree = base / "wt"
        engine.git(repo, "worktree", "add", "-q", "--detach", str(worktree))
        target = worktree / WORKTREE_FILE
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("def todo():\n    return None\n", encoding="utf-8")
        engine.git(worktree, "add", WORKTREE_FILE)
        # Dated like HEAD on purpose: an undated commit would be stamped with the wall clock,
        # and the fixture would then report a different stratum on every run.
        engine.git(
            worktree,
            "commit",
            "-q",
            "-m",
            "detached work",
            env={"GIT_AUTHOR_DATE": FIXTURE_DATE, "GIT_COMMITTER_DATE": FIXTURE_DATE},
        )

        report = engine.audit(repo)
        check("head is the fixture commit", report["repo"]["head"] == head)
        check("fixture is reproducible on any machine", _init(base / "twin") == head)
        check("object format declared", report["repo"]["object_format"] in ("sha1", "sha256"))
        check("seven classes counted", report["counts"] == EXPECTED)
        check("worktree HEAD counted as a root", report["repo"]["worktrees"] >= 2)
        check("detached worktree commit is outside HEAD", report["repo"]["commits_outside_head"] >= 2)
        classes = {finding["class"] for finding in report["findings"]}
        check("no finding is missing a class", classes <= set(engine.CLASSES))
        check("moved file keeps its path out of HEAD", any(
            f["class"] == engine.MOVED and f["path"] == "app_copy.py" for f in report["findings"]))
        check("worktree file reported as orphan code", any(
            f["class"] == engine.ORPHAN_CODE and f["path"] == WORKTREE_FILE for f in report["findings"]))
        check("findings are ordered by class then path",
              report["findings"] == sorted(report["findings"],
                                           key=lambda f: (engine.CLASSES.index(f["class"]), f["path"], f["oid"])))
        check("verdict fails on orphan code", engine.has_failure(report))
        check("cli returns 1 on orphan code", cli.main([str(repo), "--quiet"]) == cli.RC_FINDINGS)

        strata = report["age_strata"]
        check("age strata are dated against the HEAD commit, not the wall clock",
              strata["state"] == "MEASURED" and strata["as_of_source"] == "HEAD committer date")
        check("age strata put one bucket per ref, one ref per bucket",
              (strata["live"], strata["recent"], strata["stale"]) == (1, 2, 5))
        check("age strata date a moved path by the branch that holds it, not by HEAD",
              strata["live"] == 1)
        check("age strata account for every ref row",
              strata["conservation"]
              and strata["live"] + strata["recent"] + strata["stale"] + strata["history_only"]
              == strata["rows"] == 8)
        check("age strata partitions the ref rows and only those",
              strata["rows"] == sum(1 for f in report["findings"] if f["root"] == "refs"))
        check("every fixture ref carries a committer date", strata["undated_refs"] == [])
        check("the render publishes the strata it measured",
              "STRATA    as-of=1767225600 (HEAD committer date) live<=30d=1 · recent31-90d=2 · "
              "stale>90d=5 · history-only=0 of 8 ref row(s)" in engine.render(report))
        census = strata["refs"]
        check("the ref census partitions the repository's own refs",
              (census["live"], census["recent"], census["stale"]) == (1, 1, 1)
              and census["conservation"]
              and census["total"] == report["repo"]["refs"])
        check("the ref census counts refs, not worktree HEADs",
              census["total"] == 3 and report["repo"]["worktrees"] == 2)
        check("the render publishes the ref census it measured",
              "REFS      live<=30d=1 · recent31-90d=1 · stale>90d=1 of 3 ref(s)"
              in engine.render(report))
        shifted = engine.audit(repo, as_of=cli._as_of("2025-10-01"))
        check("--as-of moves the buckets without moving the rows",
              shifted["age_strata"]["live"] == 8
              and shifted["age_strata"]["rows"] == strata["rows"])
        check("a tip dated after the reference is counted live, and declared",
              shifted["age_strata"]["future_dated_rows"] == 3)
        check("--as-of moves the ref census as well as the rows",
              shifted["age_strata"]["refs"]["live"] == 3
              and shifted["age_strata"]["refs"]["total"] == census["total"])
        check("--as-of is a reference, not a gate",
              cli.main([str(repo), "--quiet", "--as-of", "2025-10-01"]) == cli.RC_FINDINGS)
        skipped_tips = engine.audit(repo, max_tip_listings=1)
        check("strata declare NO_MEDIDO when the tip listing is skipped",
              skipped_tips["age_strata"]["state"] == "NO_MEDIDO")

        excluded = engine.audit(repo, exclude_refs=("refs/custom/*",))
        check("--exclude-ref drops the excluded ref's findings",
              excluded["counts"][engine.MOVED] == 0 and excluded["counts"][engine.ORPHAN_DOC] == 0)
        check("--exclude-ref declares how many refs it left out",
              excluded["scope"]["refs excluded"] == 1)
        check("--exclude-ref shrinks the ref census by exactly the refs it named",
              excluded["age_strata"]["refs"]["total"] + excluded["scope"]["refs excluded"]
              == excluded["repo"]["refs"])
        check("--exclude-ref keeps what the other roots still hold",
              excluded["counts"][engine.ORPHAN_CODE] == EXPECTED[engine.ORPHAN_CODE] - 1)
        check("--exclude-ref keeps the secret it excluded, and names its root", any(
            f["class"] == engine.ORPHAN_SECRET_RISK and f["path"] == ".env" and f["root"] == "excluded refs"
            for f in excluded["findings"]))
        check("--exclude-ref never returns RC 0 over a secret it excluded",
              cli.main([str(repo), "--quiet", "--exclude-ref", "refs/custom/*"]) == cli.RC_FINDINGS)
        check("--exclude-ref never inflates the blobs it did not read",
              excluded["universe"]["blobs_not_named"] == UNNAMED)
        check("--exclude-ref keeps the population per object whole",
              excluded["universe"]["blobs_outside_head"]
              == excluded["universe"]["blobs_named"] + excluded["universe"]["blobs_not_named"])

        runtime = engine.audit(repo, exclude_refs=("refs/agents/*",))
        check("--exclude-ref drops runtime code noise",
              runtime["counts"][engine.ORPHAN_CODE] == EXPECTED[engine.ORPHAN_CODE] - 1)
        check("a secret that lives only in the excluded namespace survives",
              runtime["counts"][engine.ORPHAN_SECRET_RISK] == EXPECTED[engine.ORPHAN_SECRET_RISK])
        check("hidden runtime namespaces are counted even when excluded",
              runtime["hidden_refs"]["refs/agents/"] == 1)
        check("a runtime namespace excluded for noise leaves no false unread blob",
              runtime["universe"]["blobs_not_named"] == UNNAMED)

        opted_out = engine.audit(repo, exclude_refs=("refs/custom/*",), allow_excluded_secrets=True)
        check("--allow-excluded-secrets drops the excluded secret",
              opted_out["counts"][engine.ORPHAN_SECRET_RISK] == EXPECTED[engine.ORPHAN_SECRET_RISK] - 1)
        check("--allow-excluded-secrets is declared, never silent",
              opted_out["scope"]["excluded secret scan"].startswith("off"))

        narrow = engine.audit(repo, include_worktrees=False)
        check("--no-worktrees drops the worktree finding",
              narrow["counts"][engine.ORPHAN_CODE] == EXPECTED[engine.ORPHAN_CODE] - 1)

        plain = engine.audit(repo, include_unreachable=False)
        check("unreachable objects are out of the default scope",
              not any(f["path"].startswith("@unreachable/") for f in plain["findings"]))
        check("closure: HEAD plus the complement is the object database",
              plain["closure"]["odb_blobs"]
              == plain["closure"]["head_blobs"] + plain["closure"]["covered_blobs"]
              + plain["closure"]["uncovered_blobs"])
        check("closure: a repository with nothing dangling closes to zero",
              plain["closure"]["uncovered_blobs"] == 0)
        engine.git(repo, "hash-object", "-w", "--stdin", input=DANGLING_SECRET)
        strict = engine.audit(repo)
        wide = engine.audit(repo, include_unreachable=True)
        check("--unreachable surfaces a dangling secret blob", any(
            f["class"] == engine.ORPHAN_SECRET_RISK and f["path"].startswith("@unreachable/")
            for f in wide["findings"]))
        named_by_pass = sum(1 for f in wide["findings"] if f["root"] == "unreachable")
        check("closure: the gap declared by a default run is exactly what --unreachable names",
              strict["closure"]["uncovered_blobs"] == named_by_pass > 0)
        check("closure: --unreachable closes the gap it names",
              wide["closure"]["uncovered_blobs"] == 0
              and wide["closure"]["odb_blobs"] == strict["closure"]["odb_blobs"])
        check("closure: the default render declares the gap instead of omitting it",
              "reachable from no ref" in engine.render(strict)
              and "uncovered=%d" % named_by_pass in engine.render(strict))

        # A count nobody can re-derive is not a partition, so the fixture carries one blob of
        # each shape: loose (DANGLING_SECRET, no tree holds it), planted into a tree no commit
        # has, and planted into the tree of a dangling commit no ref reaches. The witness of
        # each class must check out in git, blob by blob.
        fixture_env = {
            "GIT_INDEX_FILE": str(repo / ".git" / "self-test.index"),
            "GIT_AUTHOR_DATE": FIXTURE_DATE,
            "GIT_COMMITTER_DATE": FIXTURE_DATE,
        }
        for shape in ("sin_commit", "con_commit"):
            engine.git(repo, "read-tree", "--empty", env=fixture_env)
            blob = engine.git(
                repo, "hash-object", "-w", "--stdin", input=shape + "\n", env=fixture_env
            ).strip()
            engine.git(
                repo,
                "update-index", "--add", "--cacheinfo",
                "100644,%s,%s/%s.txt" % (blob, shape, shape),
                env=fixture_env,
            )
            tree = engine.git(repo, "write-tree", env=fixture_env).strip()
            if shape == "con_commit":
                engine.git(repo, "commit-tree", tree, "-m", shape, env=fixture_env)
        shaped = engine.audit(repo, include_unreachable=True)
        part = dict(shaped["partition"], **shaped["closure"]["partition"])
        check("partition: three classes and a witness each",
              part["blobs"] == {engine.SUELTO: 1, engine.ARBOL_SIN_COMMIT: 1, engine.ARBOL_CON_COMMIT: 1}
              and part["total"] == 3
              and sum(part["blobs"].values()) == part["total"])
        check("partition: the classes account for every blob the pass scanned",
              part["total"] == shaped["universe"]["unreachable_scanned"] == len(
                  [f for f in shaped["findings"] if f["root"] == "unreachable"]))
        check("partition: two enumerations of the same gap agree",
              part["walk_gap"] == part["total"] + part["solo_reflog"] + part["sin_clasificar"]
              and part["sin_clasificar"] == 0)
        check("partition: the loose witness is held by no tree",
              part["witness"][engine.SUELTO]["parent_tree"] is None)
        held = part["witness"][engine.ARBOL_SIN_COMMIT]
        check("partition: the tree-only witness is a tree that really holds its blob",
              engine.git(repo, "cat-file", "-t", held["parent_tree"]).strip() == "tree"
              and held["blob"] in engine.git(repo, "ls-tree", "-r", held["parent_tree"]))
        kept = part["witness"][engine.ARBOL_CON_COMMIT]
        check("partition: the dangling-commit witness names the commit that still reaches it",
              engine.git(repo, "cat-file", "-t", kept["commit"]).strip() == "commit"
              and kept["commit"] != shaped["repo"]["head"])
        check("partition: the render publishes the partition it measured",
              "PARTICION SUELTO=1 · ARBOL_SIN_COMMIT=1 · ARBOL_CON_COMMIT=1 · total=3"
              in engine.render(shaped))

        counts_by_object = report["universe"]
        check("blobs outside HEAD count per object, not per path",
              counts_by_object["blobs_outside_head"]
              == counts_by_object["blobs_named"] + counts_by_object["blobs_not_named"])
        check("a credential whose path survives in HEAD is declared, not dropped",
              counts_by_object["blobs_not_named"] == UNNAMED)
        check("the default run declares the history scan is off",
              report["scope"]["history scan"] == "off")
        check("the render declares the blob it did not read, findings or not",
              "%d blob(s) outside HEAD are named by no path row" % UNNAMED
              in engine.render(report))

        history = engine.audit(repo, scan_history=True)
        check("--scan-history names a credential whose path survives in HEAD", any(
            f["class"] == engine.HISTORY_SECRET_RISK and f["path"] == "README.md"
            for f in history["findings"]))
        check("--scan-history names the credential's origin",
              all(f["root"] == "history" for f in history["findings"]
                  if f["class"] == engine.HISTORY_SECRET_RISK))
        check("--scan-history does not shrink the population it declares",
              history["universe"]["blobs_not_named"] == UNNAMED)
        check("--scan-history fails the gate", engine.has_failure(history))
        check("--scan-history returns RC 1 from the cli",
              cli.main([str(repo), "--quiet", "--scan-history"]) == cli.RC_FINDINGS)

        declaration = repo / engine.IGNORE_NAME
        history_oid = next(f["oid"] for f in history["findings"]
                           if f["class"] == engine.HISTORY_SECRET_RISK)
        env_oid = next(f["oid"] for f in report["findings"]
                       if f["class"] == engine.ORPHAN_SECRET_RISK and f["path"] == ".env")
        code_oid = next(f["oid"] for f in report["findings"]
                        if f["class"] == engine.ORPHAN_CODE and f["path"] == "orphan/handler.py")
        declaration.write_text(
            "%s  # the fixture's own history credential\n"
            "%s  # an orphaned credential: still a claim of danger\n"
            "%s  # orphan code: no declaration may quiet a lost path\n"
            "%s  # a blob this repository does not hold\n"
            % (history_oid, env_oid, code_oid, "0" * len(head)),
            encoding="utf-8",
        )
        exempted = engine.audit(repo, scan_history=True)
        check("an exemption moves a declared credential out of the gate",
              exempted["counts"][engine.EXEMPT_SECRET] == 2)
        check("the exempted blob is still listed, with the class it replaced", any(
            f["class"] == engine.EXEMPT_SECRET
            and f.get("declared") == engine.HISTORY_SECRET_RISK
            and f["path"] == "README.md"
            and f["exemption"].startswith(engine.IGNORE_NAME + ":")
            for f in exempted["findings"]))
        check("an exemption cannot silence orphan code",
              exempted["counts"][engine.ORPHAN_CODE] == EXPECTED[engine.ORPHAN_CODE])
        check("the exemption file is declared in scope",
              exempted["scope"]["exemption file"] == engine.IGNORE_NAME)
        check("declarations that never fire are named, not silent",
              exempted["exemptions"]["declared"] == 4
              and exempted["exemptions"]["applied"] == 2
              and len(exempted["exemptions"]["unused"]) == 2)
        check("the render declares the exemption it spent",
              "EXEMPT    %s declared=4 applied=2 unused=2" % engine.IGNORE_NAME
              in engine.render(exempted))
        check("an exempted secret still fails the gate on the code left beside it",
              cli.main([str(repo), "--quiet", "--scan-history"]) == cli.RC_FINDINGS)
        exempted_receipt = base / "receipt-exempt.json"
        engine.receipt(repo, exempted, exempted_receipt)
        check("the receipt carries the exemption block",
              json.loads(exempted_receipt.read_text(encoding="utf-8"))["exemptions"]["applied"] == 2)

        declaration.unlink()
        restored = engine.audit(repo, scan_history=True)
        check("withdrawing the declaration restores the claim",
              restored["counts"][engine.HISTORY_SECRET_RISK] == 1
              and restored["counts"][engine.EXEMPT_SECRET] == 0)
        check("the declaration wrote nothing into the object database",
              restored["universe"] == history["universe"])

        declaration.write_text("%s-not-a-blob-id\n" % "AKIA", encoding="utf-8")
        try:
            engine.audit(repo)
        except engine.ContractError:
            check("a malformed declaration fails the run", True)
        else:
            check("a malformed declaration fails the run", False)
        with contextlib.redirect_stderr(io.StringIO()):
            malformed = cli.main([str(repo), "--quiet"])
        check("a malformed declaration returns RC 2", malformed == cli.RC_CONTRACT)
        declaration.unlink()
        with contextlib.redirect_stderr(io.StringIO()):
            absent = cli.main([str(repo), "--quiet", "--ignore-file", str(base / "absent")])
        check("an exemption file named on the command line must exist", absent == cli.RC_CONTRACT)
        check("the detector does not read its own dictionary as a credential",
              not engine.looks_secret(b'TOKEN_SHAPES = ((b"AKIA", 16),)\n'))
        check("a bare token prefix is a hint, not a finding",
              not engine.looks_secret(b"setup: AKIA\n"))
        check("a token prefix with a body of known length is a finding",
              engine.looks_secret(b"key " + b"AKIA" + b"A" * 16))

        rescue_dir = base / "rescue"
        rows = engine.rescue(repo, report, rescue_dir)
        check("rescue writes code, secret and doc",
              len(rows) == sum(EXPECTED[kind] for kind in engine.RESCUABLE))
        check("rescue skips moved and residue",
              {row["path"].split("/", 1)[0] for row in rows} == {"ORPHAN_CODE", "ORPHAN_SECRET_RISK", "ORPHAN_DOC"})
        check("rescue verifies every re-hash",
              all(engine.object_id((rescue_dir / row["path"]).read_bytes(), report["repo"]["object_format"]) == row["oid"]
                  for row in rows))
        sums = (rescue_dir / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
        check("SHA256SUMS has one line per rescued file", len(sums) == len(rows))
        check("rescue directory is 0700", (os.stat(rescue_dir).st_mode & 0o777) == 0o700)
        check("rescued files are 0600",
              all((os.stat(rescue_dir / row["path"]).st_mode & 0o777) == 0o600 for row in rows))

        first, second = base / "receipt-a.json", base / "receipt-b.json"
        engine.receipt(repo, report, first)
        engine.receipt(repo, report, second)
        check("receipt is deterministic", first.read_bytes() == second.read_bytes())
        check("receipt carries a sha256 per finding",
              all("sha256" in finding for finding in json.loads(first.read_text(encoding="utf-8"))["findings"]))
        check("the receipt carries the strata it was signed with",
              json.loads(first.read_text(encoding="utf-8"))["age_strata"]["live"] == 1)

        clean = base / "clean"
        _init(clean)
        clean_report = engine.audit(clean)
        check("clean repository reports nothing", sum(clean_report["counts"].values()) == 0)
        check("clean repository leaves nothing unnamed", clean_report["universe"]["blobs_not_named"] == 0)
        check("clean repository returns RC 0", cli.main([str(clean), "--quiet"]) == cli.RC_CLEAN)

        docs = _init(base / "docs-only")
        docs_side = _commit(base / "docs-only", {"notes/plan.md": "# plan\n"}, "docs only", parent=docs)
        engine.git(base / "docs-only", "update-ref", "refs/custom/docs", docs_side)
        check("orphan documentation does not fail the gate",
              cli.main([str(base / "docs-only"), "--quiet"]) == cli.RC_CLEAN)

        not_a_repo = base / "not-a-repo"
        not_a_repo.mkdir()
        with contextlib.redirect_stderr(io.StringIO()):
            invalid = cli.main([str(not_a_repo), "--quiet"])
        check("invalid repository returns RC 2", invalid == cli.RC_CONTRACT)

        try:
            engine.audit(base / "does-not-exist")
        except engine.ContractError:
            check("missing path raises the contract error", True)
        else:
            check("missing path raises the contract error", False)

        from . import prune

        fixture = _prune_fixture(base / "prune")
        prepo = fixture["repo"]
        document = prune.plan(prepo)
        check("prune plan names the merged ref past the threshold, and only that one",
              [row["ref"] for row in document["plan"]] == ["refs/heads/old-merged"])
        check("prune plan keeps the trunk, the recent and the unmerged ref, each by reason",
              {row["ref"]: row["reason"] for row in document["kept"]}
              == {"refs/heads/main": prune.TRUNK, "refs/heads/recent-merged": prune.RECENT,
                  "refs/heads/unmerged": prune.HELD})
        check("prune plan dates itself by the base commit, never by the wall clock",
              prune.plan(prepo)["body_sha256"] == document["body_sha256"])
        check("prune plan declares the scope it read",
              document["scope"]["ref_prefixes"] == ["refs/heads/"] and document["counts"]["scoped"] == 4)

        plan_path, census_path = base / "prune-plan.json", base / "prune-census.json"
        with contextlib.redirect_stdout(io.StringIO()):
            rc_plan = cli.main([str(prepo), "--prune-plan", str(plan_path)])
        check("prune plan writes the document it names and returns RC 0",
              rc_plan == cli.RC_CLEAN and json.loads(plan_path.read_text(encoding="utf-8"))["kind"] == "prune-plan")
        with contextlib.redirect_stdout(io.StringIO()):
            rc_open = cli.main([str(prepo), "--verify-prune", "--plan", str(plan_path)])
        check("a plan that has not run is a finding, not a pass", rc_open == cli.RC_FINDINGS)

        engine.git(prepo, "update-ref", "-d", "refs/heads/old-merged")
        with contextlib.redirect_stdout(io.StringIO()):
            rc_census = cli.main([str(prepo), "--prune-census", str(census_path), "--plan", str(plan_path)])
        check("a census binds to the plan it certifies",
              rc_census == cli.RC_CLEAN
              and json.loads(census_path.read_text(encoding="utf-8"))["plan_sha256"] == document["body_sha256"])
        done_report = prune.verify(prune.load(plan_path, prune.PLAN_KIND),
                                   prune.load(census_path, prune.CENSUS_KIND))
        with contextlib.redirect_stdout(io.StringIO()):
            rc_done = cli.main([str(base / "no-such-repo"), "--verify-prune", "--plan", str(plan_path),
                                "--census", str(census_path)])
        check("a planned ref gone by object id is DELETED, from two documents and no repository",
              rc_done == cli.RC_CLEAN)

        tampered = json.loads(plan_path.read_text(encoding="utf-8"))
        tampered["as_of"] += 1
        tampered_path = base / "prune-plan-tampered.json"
        tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()):
            rc_tampered = cli.main([str(prepo), "--verify-prune", "--plan", str(tampered_path)])
        check("one changed byte in a signed document is a contract error, not a verdict",
              rc_tampered == cli.RC_CONTRACT)
        with contextlib.redirect_stderr(io.StringIO()):
            rc_usage = cli.main([str(prepo), "--verify-prune"])
        check("prune verification without a plan is a contract error", rc_usage == cli.RC_CONTRACT)
        check("the prune verbs never invent a fourth exit code",
              {rc_plan, rc_open, rc_census, rc_done, rc_tampered, rc_usage}
              == {cli.RC_CLEAN, cli.RC_FINDINGS, cli.RC_CONTRACT})

        # Two fixtures built by the same code hold the same objects, so the foreign plan has to
        # differ in what it says, not in where it was measured.
        foreign = _prune_fixture(base / "prune-foreign")
        foreign_path = base / "prune-foreign-plan.json"
        foreign_plan = prune.plan(foreign["repo"], older_than_days=0, include_unmerged=True)
        foreign_path.write_text(json.dumps(foreign_plan), encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            rc_foreign = cli.main([str(foreign["repo"]), "--quiet", "--verify-prune",
                                   "--plan", str(foreign_path), "--census", str(census_path)])
        check("a census of another plan is two subjects, and fails the contract",
              rc_foreign == cli.RC_CONTRACT and foreign_plan["body_sha256"] != document["body_sha256"])

        moved = _prune_fixture(base / "prune-moved")
        moved_plan = prune.plan(moved["repo"], older_than_days=0, include_unmerged=True)
        engine.git(moved["repo"], "update-ref", "refs/heads/unmerged", moved["recent"])
        moved_report = prune.verify(moved_plan, prune.census(moved["repo"], moved_plan))
        check("a planned name that now holds another object is MOVED",
              [row["ref"] for row in moved_report["rows"] if row["verdict"] == prune.MOVED]
              == ["refs/heads/unmerged"])

        coll = _prune_fixture(base / "prune-collateral")
        coll_plan = prune.plan(coll["repo"])
        engine.git(coll["repo"], "update-ref", "-d", "refs/heads/recent-merged")
        coll_report = prune.verify(coll_plan, prune.census(coll["repo"], coll_plan))
        check("a ref the plan kept but the caller deleted is COLLATERAL",
              [row["ref"] for row in coll_report["rows"] if row["verdict"] == prune.COLLATERAL]
              == ["refs/heads/recent-merged"])

        gone = _prune_fixture(base / "prune-object-missing")
        gone_plan = prune.plan(gone["repo"], older_than_days=0, include_unmerged=True)
        engine.git(gone["repo"], "update-ref", "-d", "refs/heads/unmerged")
        engine.git(gone["repo"], "reflog", "expire", "--expire-unreachable=now", "--all")
        engine.git(gone["repo"], "prune", "--expire=now")
        gone_report = prune.verify(gone_plan, prune.census(gone["repo"], gone_plan))
        check("a planned object destroyed by git prune is OBJECT_MISSING",
              [row["ref"] for row in gone_report["rows"] if row["verdict"] == prune.OBJECT_MISSING]
              == ["refs/heads/unmerged"])

    if failures:
        print("SELF-TEST FAILED: %d of %d checks" % (len(failures), len(checks)))
        for label in failures:
            print("  FAIL  %s" % label)
        return 1

    print("SELF-TEST passed: %d checks on a synthetic repository" % len(checks))
    print("fixture classes: %s" % " · ".join("%s=%d" % (kind, EXPECTED[kind]) for kind in engine.CLASSES))
    print(
        "fixture closure: odb-blobs=%d = head=%d + complement=%d + uncovered=%d"
        % (
            wide["closure"]["odb_blobs"],
            wide["closure"]["head_blobs"],
            wide["closure"]["covered_blobs"],
            wide["closure"]["uncovered_blobs"],
        )
    )
    print(
        "fixture partition: %s · total=%d · solo-reflog=%d · sin-clasificar=%d"
        % (
            " · ".join(
                "%s=%d" % (kind, shaped["partition"]["blobs"][kind])
                for kind in (engine.SUELTO, engine.ARBOL_SIN_COMMIT, engine.ARBOL_CON_COMMIT)
            ),
            shaped["partition"]["total"],
            shaped["closure"]["partition"]["solo_reflog"],
            shaped["closure"]["partition"]["sin_clasificar"],
        )
    )
    print(
        "fixture witness: %s"
        % " · ".join(
            "%s=blob:%s%s"
            % (
                kind,
                shaped["partition"]["witness"][kind]["blob"][:8],
                "@tree:" + shaped["partition"]["witness"][kind]["parent_tree"][:8]
                if shaped["partition"]["witness"][kind]["parent_tree"]
                else "",
            )
            for kind in (engine.SUELTO, engine.ARBOL_SIN_COMMIT, engine.ARBOL_CON_COMMIT)
        )
    )
    print(
        "fixture strata: live<=30d=%d · recent31-90d=%d · stale>90d=%d · history-only=%d "
        "of %d ref rows, as-of HEAD %d"
        % (
            strata["live"],
            strata["recent"],
            strata["stale"],
            strata["history_only"],
            strata["rows"],
            strata["as_of"],
        )
    )
    print(
        "fixture refs: live<=30d=%d · recent31-90d=%d · stale>90d=%d of %d ref(s)"
        % (census["live"], census["recent"], census["stale"], census["total"])
    )
    print(
        "fixture verdict: RC 1 · rescue %d files re-hashed · receipt byte-identical · "
        "clean RC 0 · invalid RC 2" % len(rows)
    )
    print(
        "fixture prune: planned=%d kept=%d · %s"
        % (
            len(document["plan"]),
            len(document["kept"]),
            " · ".join(
                "%s=%d" % (verdict, sum(report["counts"][verdict]
                                        for report in (done_report, moved_report, coll_report, gone_report)))
                for verdict in (prune.DELETED, prune.NOT_DELETED, prune.MOVED, prune.COLLATERAL,
                                prune.OBJECT_MISSING)
            ),
        )
    )
    return 0
