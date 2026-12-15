"""Synthetic retention fixtures: real Git history, no network, no real records.

Requirement IDs (RET-n) are defined in docs/agent-data-contract.md.
"""
import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from src import agent_retention
from src.agent_publication import publish_articles, publish_wikis
from src.agent_retention import plan_retention, prune
from src.monthly_store import MonthlyStore, StorageError, put_object, write_snapshot
from src.publication_check import verify_publication
from test_monthly_store import article

REPO = Path(__file__).resolve().parents[1]
AGENT = "frontend/public/data/agent"


def git(root, *args):
    # Ignore the developer's global hooks and templates in synthetic repositories.
    isolated = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.check_output(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
        cwd=root, text=True, stderr=subprocess.STDOUT, env=isolated)


class Site:
    """A miniature repository published once per commit, like the crawler."""

    def __init__(self, root: Path):
        self.root, self.agent = root, root / AGENT
        self.store = MonthlyStore(root / "index/master-index.json")
        self.versions, self.wikis = [], []
        root.mkdir(parents=True, exist_ok=True)
        git(root, "init", "-q", "-b", "main")

    def cite(self, snapshot_id, page="market-global"):
        row = next(r for r in self.store.load(snapshot_id=self.backend[snapshot_id]) if r["uid"] == "a1")
        refs = [{"article_id": "a1", "revision_id": row["_lineage"]["revision_id"], "snapshot_id": snapshot_id}]
        folder = self.root / "compiled/monthly/2026-08"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{page}.md").write_text(
            "---\nperiod: 2026-08\nsource_refs: " + json.dumps(refs) + "\n---\nSynthetic finding [1].")

    def build(self, text):
        rows = self.store.load() if self.versions else [
            article(), article("b2", "2013-05-21", title="Unrelated archive item", title_en="Unrelated archive item",
                               source_url="https://example.test/archive")]
        self.store.save([{**row, "summary": text} for row in rows])
        rows = self.store.load()
        data = self.agent.parent
        data.mkdir(parents=True, exist_ok=True)
        (data / "articles-manifest.json").write_text(json.dumps({"months": [{"file": "articles-2026-08.json"}]}))
        (data / "articles-2026-08.json").write_text(json.dumps(rows))
        article_manifest = publish_articles(rows, self.agent)
        wiki_manifest = publish_wikis(self.root / "compiled/monthly", self.agent, rows)
        self.versions.append(article_manifest["snapshot_id"])
        self.wikis.append(wiki_manifest["snapshot_id"])
        self.backend = {**getattr(self, "backend", {}),
                        article_manifest["snapshot_id"]: self.store.manifest()["snapshot_id"]}

    def publish(self, text):
        self.build(text)
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", text)

    def snapshot(self, snapshot_id):
        return self.agent / "snapshots" / f"{snapshot_id}.json"

    def manifest(self, snapshot_id):
        return json.loads(self.snapshot(snapshot_id).read_text())

    def files(self, base=None):
        base = base or self.agent
        return {str(p.relative_to(base)): p.read_bytes() for p in base.rglob("*") if p.is_file()}

    def readable(self, snapshot_id):
        """Every catalog and shard of one version exists."""
        manifest = self.manifest(snapshot_id)
        return all((self.agent / ref["file"]).exists()
                   for ref in [*manifest["shards"], *manifest["catalogs"].values()])


@pytest.fixture
def site(tmp_path):
    """Versions 0..5; the Wiki cites version 1 from version 2 onwards."""
    result = Site(tmp_path / "repo")
    result.publish("v0")
    result.publish("v1")
    result.cite(result.versions[1])
    for number in range(2, 6):
        result.publish(f"v{number}")
    return result


# RET-1: dry run is the default.
def test_dry_run_lists_exact_unreachable_files_and_changes_nothing(site, capsys, monkeypatch):
    before = site.files()
    monkeypatch.setattr(agent_retention, "ROOT", site.root)
    agent_retention.main(["--keep-versions", "2"])
    assert site.files() == before
    output = capsys.readouterr().out
    assert f"snapshots/{site.versions[0]}.json" in output
    for kept in (site.versions[1], site.versions[4], site.versions[5]):
        assert f"snapshots/{kept}.json" not in output
    agent_retention.main(["--keep-versions", "2", "--apply"])
    listed = {line for line in output.splitlines() if line.endswith(".json")}
    assert set(before) - set(site.files()) == listed


# RET-2: current + the most recently published versions.
@pytest.mark.parametrize("keep", [1, 2, 3])
def test_keeps_recent_versions_complete(site, keep):
    prune(site.root, keep, apply=True)
    for version in site.versions[-keep:]:
        assert site.readable(version)
    for version in site.versions[2:-keep]:
        assert not site.snapshot(version).exists()


def test_recency_is_publication_order_not_file_time_or_article_date(site):
    # actions/checkout gives every file the same mtime; these mtimes are reversed.
    for age, version in enumerate(site.versions):
        os.utime(site.snapshot(version), (2_000_000_000 - age * 1000,) * 2)
    assert len({site.manifest(v)["newest_date"] for v in site.versions}) == 1
    prune(site.root, 2, apply=True)
    assert [site.snapshot(v).exists() for v in site.versions] == [False, True, False, False, True, True]


def test_version_built_this_run_counts_before_it_is_committed(site):
    site.build("v6")
    prune(site.root, 2, apply=True)
    assert site.readable(site.versions[6]) and site.readable(site.versions[5])
    assert not site.snapshot(site.versions[4]).exists()


def test_wiki_version_published_with_a_kept_article_version_is_kept(site):
    site.cite(site.versions[5])  # Wiki now cites version 5 instead of version 1
    site.publish("v6")
    prune(site.root, 2, apply=True)
    # v5 is in the window, so its Wiki and the version that Wiki cites stay readable.
    assert site.snapshot(site.wikis[5]).exists()
    assert site.readable(site.versions[1])
    site.publish("v7")
    prune(site.root, 2, apply=True)
    assert not site.snapshot(site.wikis[5]).exists()
    assert not site.snapshot(site.versions[1]).exists()


# RET-3: citation targets are never deleted, however old.
def test_version_cited_by_wiki_survives_and_publication_gate_passes(site):
    result = prune(site.root, 1, apply=True)
    assert result["deleted_files"] > 0
    assert site.readable(site.versions[1])
    checked = verify_publication(site.root, site.store.load())
    assert checked["wiki_lineage"] == {"explicit_citation_links": 1}
    assert checked["public_files"] == result["public_files_after"]


def test_reference_added_by_a_future_schema_is_followed(site):
    manifest = site.manifest(site.versions[5])
    manifest.pop("snapshot_id")
    file, sha, size = put_object(site.agent, [["future"]], "objects/future")
    manifest["future_index"] = {"nested": [{"file": file, "sha256": sha, "bytes": size}]}
    write_snapshot(site.agent, manifest, site.agent / "manifest.json")
    prune(site.root, 1, apply=True)
    assert (site.agent / file).exists()


# RET-4: one unresolved reference aborts before the first deletion.
def break_cited_snapshot(site):
    site.snapshot(site.versions[1]).unlink()


def break_cited_catalog(site):
    (site.agent / next(iter(site.manifest(site.versions[1])["catalogs"].values()))["file"]).unlink()


def break_cited_shard(site):
    (site.agent / site.manifest(site.versions[1])["shards"][0]["file"]).unlink()


def break_current_wiki_page(site):
    (site.agent / next(iter(site.manifest(site.wikis[5])["pages"].values()))["file"]).unlink()


def break_recent_snapshot(site):
    site.snapshot(site.versions[4]).unlink()


def break_recent_shard(site):
    (site.agent / site.manifest(site.versions[4])["shards"][0]["file"]).unlink()


def break_recent_checksum(site):
    (site.agent / site.manifest(site.versions[4])["shards"][0]["file"]).write_text("[]")


def break_current_manifest(site):
    (site.agent / "manifest.json").unlink()


def break_current_snapshot(site):
    site.snapshot(site.versions[5]).unlink()


def break_reference_path(site):
    manifest = site.manifest(site.versions[5])
    manifest.pop("snapshot_id")
    shard = manifest["shards"][0]
    outside = f"../../{shard['sha256']}.json"  # intact file, but outside the publication
    (site.agent / outside).write_bytes((site.agent / shard["file"]).read_bytes())
    shard["file"] = outside
    write_snapshot(site.agent, manifest, site.agent / "manifest.json")


def break_reference_hash(site):
    manifest = site.manifest(site.versions[5])
    manifest.pop("snapshot_id")
    manifest["shards"][0]["sha256"] = "f" * 64
    write_snapshot(site.agent, manifest, site.agent / "manifest.json")


def break_snapshot_identity(site):
    site.snapshot(site.versions[4]).write_bytes(site.snapshot(site.versions[3]).read_bytes())


@pytest.mark.parametrize("damage", [
    break_cited_snapshot, break_cited_catalog, break_cited_shard, break_current_wiki_page,
    break_recent_snapshot, break_recent_shard, break_recent_checksum,
    break_current_manifest, break_current_snapshot, break_reference_path, break_reference_hash,
    break_snapshot_identity,
])
def test_unresolved_reference_aborts_without_deleting(site, damage):
    damage(site)
    before = site.files()
    with pytest.raises(StorageError):
        prune(site.root, 2, apply=True)
    assert site.files() == before


def test_command_fails_the_workflow_step_on_unresolved_reference(site, monkeypatch, capsys):
    break_cited_shard(site)
    monkeypatch.setattr(agent_retention, "ROOT", site.root)
    with pytest.raises(SystemExit) as error:
        agent_retention.main(["--keep-versions", "2", "--apply"])
    assert error.value.code == 1
    assert "DATA_UNAVAILABLE" in capsys.readouterr().err


@pytest.mark.parametrize("keep", [0, -1])
def test_current_version_cannot_be_configured_away(site, keep):
    with pytest.raises(StorageError, match="INVALID_ARGUMENT"):
        prune(site.root, keep, apply=True)


# RET-5: idempotent.
def test_second_run_changes_nothing(site):
    assert prune(site.root, 2, apply=True)["deleted_files"] > 0
    after = site.files()
    assert prune(site.root, 2, apply=True)["deleted_files"] == 0
    git(site.root, "add", "-A")
    git(site.root, "commit", "-qm", "pruned")
    assert prune(site.root, 2, apply=True)["deleted_files"] == 0
    assert site.files() == after


def test_rebuilding_after_prune_restores_nothing(site):
    """translation-backfill.yml rebuilds derived data and requires no diff."""
    prune(site.root, 2, apply=True)
    after = site.files()
    rows = site.store.load()
    publish_articles(rows, site.agent)
    publish_wikis(site.root / "compiled/monthly", site.agent, rows)
    assert site.files() == after


# RET-6: only hash-named objects below data/agent are candidates.
def test_never_touches_files_outside_agent_or_with_unknown_names(site):
    name = "a" * 64 + ".json"
    keep = [site.root / "index/objects/2026-08" / name, site.root / "index/snapshots" / name,
            site.root / "repairs" / name, site.agent.parent / name,
            site.agent / name, site.agent / "notes.json", site.agent / "other" / name,
            site.agent / "objects/wiki/readme.txt", site.agent / "snapshots/latest.json"]
    for path in keep:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}")
    outside = {k: v for k, v in site.files(site.root).items() if not k.startswith((AGENT, ".git/"))}
    result = prune(site.root, 1, apply=True)
    assert all(path.exists() for path in keep)
    assert {k: v for k, v in site.files(site.root).items() if not k.startswith((AGENT, ".git/"))} == outside
    assert result["unrecognized_files"] == 5


def test_symlink_is_not_followed_or_removed(site, tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    victim = target / ("b" * 64 + ".json")
    victim.write_text("{}")
    (site.agent / "objects/linked").symlink_to(target)
    link = site.agent / "objects/2026-08" / victim.name
    link.symlink_to(victim)
    prune(site.root, 1, apply=True)
    assert victim.exists() and link.is_symlink()


# RET-7: publication order must be provable.
def test_unreadable_git_history_aborts(site):
    (site.root / ".git").rename(site.root / "git-moved")
    before = site.files()
    with pytest.raises(StorageError, match="git log"):
        prune(site.root, 2, apply=True)
    assert site.files() == before


def test_shallow_checkout_aborts(site, tmp_path):
    clone = tmp_path / "shallow"
    git(tmp_path, "clone", "-q", "--depth", "1", f"file://{site.root}", str(clone))
    with pytest.raises(StorageError, match="shallow"):
        prune(clone, 2, apply=True)
    assert len(list((clone / AGENT / "snapshots").iterdir())) == len(site.files(site.agent / "snapshots"))


def test_squashed_history_keeps_versions_of_unknown_age(site):
    git(site.root, "checkout", "-q", "--orphan", "squashed")
    git(site.root, "commit", "-qm", "squashed")
    assert prune(site.root, 2, apply=True)["deleted_files"] == 0
    # Once enough new versions are published the window is known again.
    site.publish("v6")
    prune(site.root, 2, apply=True)
    assert not site.snapshot(site.versions[4]).exists()


def test_raising_the_limit_later_skips_versions_already_removed(site):
    prune(site.root, 1, apply=True)
    git(site.root, "add", "-A")
    git(site.root, "commit", "-qm", "pruned")
    result = prune(site.root, 4, apply=True)
    assert result["deleted_files"] == 0
    assert site.readable(site.versions[5])


# RET-8: the crawler applies it, and the deletion lands in the crawl commit.
def workflow(name):
    return yaml.load((REPO / f".github/workflows/{name}.yml").read_text(), Loader=yaml.BaseLoader)


def test_crawl_prunes_between_build_and_gate_and_fails_loudly():
    steps = workflow("crawl")["jobs"]["crawl"]["steps"]

    def position(text):
        matches = [(i, s["run"].index(text)) for i, s in enumerate(steps) if text in s.get("run", "")]
        assert matches, text
        return matches[0]

    command = "python -m src.agent_retention --apply"
    assert (position("python -m src.agent_publication") < position(command)
            < position("python -m src.publication_check") < position("git add -A -- .")
            < position("wrangler pages deploy"))
    step = steps[position(command)[0]]
    assert "continue-on-error" not in step and "if" not in step
    assert "||" not in step["run"]
    assert next(s for s in steps if "actions/checkout" in s.get("uses", ""))["with"]["fetch-depth"] == "0"
    report = next(s for s in steps if s.get("name") == "Report failure to ops-inbox")
    assert report["if"] == "failure()" and steps.index(report) > steps.index(step)


def test_only_the_crawler_prunes():
    # translation_batch_check rejects every "D" path, so a reviewed batch that
    # also pruned would be unreleasable.
    for path in (REPO / ".github/workflows").glob("*.yml"):
        assert ("agent_retention" in path.read_text()) == (path.name == "crawl.yml"), path.name


def test_deletions_and_new_version_share_one_commit(site, monkeypatch):
    site.build("v6")
    prune(site.root, 2, apply=True)
    git(site.root, "add", "-A", "--", ".", ":!gha-creds-*.json")
    monkeypatch.setattr("src.publication_check.ROOT", site.root)
    from src.publication_check import verify_staged
    verify_staged()
    git(site.root, "commit", "-qm", "chore: daily crawl")
    changes = git(site.root, "show", "--no-renames", "--name-status", "--format=", "HEAD").splitlines()
    assert f"A\t{AGENT}/snapshots/{site.versions[6]}.json" in changes
    assert f"D\t{AGENT}/snapshots/{site.versions[4]}.json" in changes
    assert git(site.root, "status", "--porcelain") == ""


def test_plan_reports_counts_by_class(site):
    plan = plan_retention(site.root, 2)
    kept, removed = plan.summary()["kept"], plan.summary()["removed"]
    before = {path for path in site.files() if "/" in path}
    assert sum(c["files"] for c in kept.values()) + sum(c["files"] for c in removed.values()) == len(before)
    assert set(kept) == {"article_shards", "catalogs", "snapshots", "wiki_pages"}
