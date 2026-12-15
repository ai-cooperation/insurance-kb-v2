"""Delete published Agent files that nothing kept can reach.

Every publication adds about 75 immutable files to frontend/public/data/agent and
publication_check stops the crawler above 15,000 public files. On 2026-12-15
there were 14,130, so the crawler was days away from stopping itself.

⚠️ Read before changing (contract and test matrix: docs/agent-data-contract.md)
- Reachability decides, never dates. File times are useless (actions/checkout
  writes every file at once) and a year-old version may still be cited.
- NEVER delete a version cited by a kept Wiki page. publication_check and the
  MCP get_article tool read the cited snapshot, its catalog and its shard.
- Any reference that does not resolve aborts the run before the first deletion.
  Do not turn that into a warning: the broken file may be the only thing that
  shows another file is still needed.
- References are found by shape ({"file", "sha256"} or "snapshot_id"), not by
  field name, so a new manifest field is followed instead of silently deleted.
- Run after agent_publication and before publication_check, in crawl.yml only.
  The gate then checks the pruned tree and the deletions join the crawl commit.
  translation_batch_check rejects deleted paths, so a reviewed translation
  batch must never prune.
- index/ also keeps immutable objects, but it is the source of truth and is not
  published. It is out of scope here.
- A removed version is gone from the site (Pages answers unknown paths with
  index.html and HTTP 200) but stays in Git: `git checkout <commit> -- <path>`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from src.monthly_store import StorageError, check_manifest, read_json

ROOT = Path(__file__).resolve().parents[1]
AGENT = "frontend/public/data/agent"
MANIFESTS = ("manifest.json", "wiki-manifest.json")

# About 14 days at two crawls a day, the same window in which a failed D1 sync
# plan can be recovered. Hard floor: list_articles cursors pin a version for
# 48 hours, and the busiest 48 hours so far published 12 versions.
KEEP_VERSIONS = 28

# Only hash-named files are candidates. Anything else is reported and left alone.
OBJECT = re.compile(r"(snapshots|catalogs|objects(?:/[A-Za-z0-9_-]+)?)/[a-f0-9]{64}\.json")


@dataclass(frozen=True)
class RetentionPlan:
    keep: dict[str, int]
    remove: dict[str, int]
    unrecognized: int
    public_files: int

    def summary(self) -> dict:
        return {"kept": _by_class(self.keep), "removed": _by_class(self.remove)}


def _by_class(files: dict[str, int]) -> dict:
    result: dict[str, dict[str, int]] = {}
    for path, size in sorted(files.items()):
        folder = path.rsplit("/", 1)[0]
        name = {"snapshots": "snapshots", "catalogs": "catalogs", "objects/wiki": "wiki_pages",
                "objects/search": "legacy_search_shards"}.get(folder, "article_shards")
        entry = result.get(name, {"files": 0, "bytes": 0})
        result[name] = {"files": entry["files"] + 1, "bytes": entry["bytes"] + size}
    return result


def _git(root: Path, *args: str) -> str:
    try:
        return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", None) or exc
        raise StorageError(f"DATA_UNAVAILABLE: git {args[0]}: {detail}") from exc


def _snapshot_ids(agent: Path) -> set[str]:
    return {path.stem for path in (agent / "snapshots").glob("*.json") if OBJECT.fullmatch(f"snapshots/{path.name}")}


def recent_snapshots(root: Path, keep: int) -> set[str]:
    """Return the last `keep` published article versions and the Wikis published with them.

    Manifests carry no timestamp, so order comes from the commits that replaced
    them on main. The version built by this run is not committed yet: it is first.
    """
    agent = root / AGENT
    article, wiki = (check_manifest(read_json(agent / name))["snapshot_id"] for name in MANIFESTS)
    articles, wikis = {article}, {wiki}
    paths = [f"{AGENT}/{name}" for name in MANIFESTS]
    for commit in _git(root, "log", "--first-parent", "--format=%H", "--", *paths).split():
        article, wiki = (check_manifest(json.loads(_git(root, "show", f"{commit}:{path}")))["snapshot_id"]
                         for path in paths)
        if article not in articles and len(articles) == keep:
            break
        articles, wikis = articles | {article}, wikis | {wiki}
    if len(articles) < keep:
        if _git(root, "rev-parse", "--is-shallow-repository").strip() == "true":
            raise StorageError("DATA_UNAVAILABLE: shallow checkout cannot prove publication order; use fetch-depth: 0")
        # New or squashed repository: versions on disk have unknown age. Keep
        # them all; the window is known again after `keep` more publications.
        return articles | wikis | _snapshot_ids(agent)
    # A version absent from both disk and HEAD was pruned before the limit was
    # raised. One that HEAD still has is damage, so leave it in and let it fail.
    tracked = set(_git(root, "ls-tree", "--name-only", "HEAD", f"{AGENT}/snapshots/").split())
    return {item for item in articles | wikis
            if (agent / f"snapshots/{item}.json").exists() or f"{AGENT}/snapshots/{item}.json" in tracked}


def _references(value: object) -> Iterator[str]:
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            if "file" in item:
                file = str(item["file"])
                if Path(file).stem != item.get("sha256"):
                    raise StorageError(f"INTEGRITY_ERROR: reference hash differs from its file name: {file}")
                yield file
            if "snapshot_id" in item:
                yield f"snapshots/{item['snapshot_id']}.json"
            pending.extend(v for v in item.values() if isinstance(v, (dict, list)))
        elif isinstance(item, list):
            pending.extend(v for v in item if isinstance(v, (dict, list)))


def _read_references(agent: Path, relative: str) -> set[str]:
    """Verify one file against its name and return the files it points to."""
    if not OBJECT.fullmatch(relative):
        raise StorageError(f"INTEGRITY_ERROR: invalid reference path: {relative}")
    path = agent / relative
    if relative.startswith("snapshots/"):
        manifest = check_manifest(read_json(path))
        if manifest["snapshot_id"] != path.stem:
            raise StorageError(f"INTEGRITY_ERROR: snapshot differs from its file name: {relative}")
        return set(_references(manifest))
    try:
        payload = path.read_bytes()
    except OSError as exc:
        raise StorageError(f"DATA_UNAVAILABLE: {relative}") from exc
    if hashlib.sha256(payload).hexdigest() != path.stem:
        raise StorageError(f"INTEGRITY_ERROR: checksum mismatch: {relative}")
    # Article shards are most of the bytes and contain no references. A quote
    # inside article text is escaped in JSON, so it cannot match these keys.
    if b'"file"' not in payload and b'"snapshot_id"' not in payload:
        return set()
    return set(_references(json.loads(payload)))


def reachable_files(agent: Path, snapshot_ids: set[str]) -> set[str]:
    seen: set[str] = set()
    pending = {f"snapshots/{item}.json" for item in snapshot_ids}
    while pending:
        relative = pending.pop()
        seen.add(relative)
        pending |= _read_references(agent, relative) - seen
    return seen


def plan_retention(root: Path, keep_versions: int = KEEP_VERSIONS) -> RetentionPlan:
    if keep_versions < 1:
        raise StorageError("INVALID_ARGUMENT: keep at least the current version")
    agent = root / AGENT
    reachable = reachable_files(agent, recent_snapshots(root, keep_versions))
    files = {str(path.relative_to(agent)): path for path in agent.rglob("*")
             if path.is_symlink() or path.is_file()}
    candidates = {name: path.stat().st_size for name, path in files.items()
                  if OBJECT.fullmatch(name) and not path.is_symlink()}
    return RetentionPlan(
        keep={name: size for name, size in candidates.items() if name in reachable},
        remove={name: size for name, size in candidates.items() if name not in reachable},
        unrecognized=len(files) - len(candidates) - sum(name in files for name in MANIFESTS),
        public_files=sum(path.is_file() for path in (root / "frontend/public").rglob("*")),
    )


def prune(root: Path, keep_versions: int = KEEP_VERSIONS, apply: bool = False) -> dict:
    """Plan completely, then delete only when `apply` is set."""
    plan = plan_retention(root, keep_versions)
    if apply:
        # Snapshots first: an interrupted run must not leave a version that
        # looks available while its objects are gone.
        for name in sorted(plan.remove, key=lambda item: (not item.startswith("snapshots/"), item)):
            (root / AGENT / name).unlink()
    else:
        for name in sorted(plan.remove):
            print(name)
    deleted = len(plan.remove) if apply else 0
    return {"mode": "apply" if apply else "dry-run", "keep_versions": keep_versions,
            "unreachable_files": len(plan.remove), "deleted_files": deleted,
            "public_files_before": plan.public_files, "public_files_after": plan.public_files - deleted,
            "unrecognized_files": plan.unrecognized, **plan.summary()}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="List, or with --apply delete, unreachable Agent publication files.")
    parser.add_argument("--keep-versions", type=int, default=KEEP_VERSIONS,
                        help="recent article versions to keep, including the current one (default: %(default)s)")
    parser.add_argument("--apply", action="store_true", help="delete; without it nothing changes")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(prune(ROOT, args.keep_versions, args.apply), indent=2))
    except (StorageError, OSError, ValueError) as exc:
        parser.exit(1, f"agent-retention: {exc}\n")


if __name__ == "__main__":
    main()
