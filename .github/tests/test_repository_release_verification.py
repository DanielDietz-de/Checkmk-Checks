from __future__ import annotations

import hashlib
import importlib.util
import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/verify_repository_release.py"


def _load():
    spec = importlib.util.spec_from_file_location("verify_repository_release", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _dist(path: Path, payload: bytes = b"package") -> Path:
    (path / "alpha").mkdir(parents=True)
    package = path / "alpha/alpha-1.0.0.mkp"
    package.write_bytes(payload)
    (path / "packages.json").write_text(
        json.dumps(
            [
                {
                    "package_dir": "alpha",
                    "name": "alpha",
                    "version": "1.0.0",
                    "path": "alpha/alpha-1.0.0.mkp",
                }
            ]
        ),
        encoding="utf-8",
    )
    return path


def test_identical_artifacts_are_accepted(tmp_path: Path) -> None:
    module = _load()
    assert module.verify_artifacts(_dist(tmp_path / "a"), _dist(tmp_path / "b")) == 1


def test_nondeterministic_artifacts_are_rejected(tmp_path: Path) -> None:
    module = _load()
    with pytest.raises(ValueError, match="nondeterministic"):
        module.verify_artifacts(
            _dist(tmp_path / "a", b"first"),
            _dist(tmp_path / "b", b"second"),
        )


def test_unsafe_index_path_is_rejected(tmp_path: Path) -> None:
    module = _load()
    source = _dist(tmp_path / "a")
    rebuilt = _dist(tmp_path / "b")
    for dist in (source, rebuilt):
        index = json.loads((dist / "packages.json").read_text(encoding="utf-8"))
        index[0]["path"] = "../alpha-1.0.0.mkp"
        (dist / "packages.json").write_text(json.dumps(index), encoding="utf-8")
    with pytest.raises(ValueError, match="unexpected package path"):
        module.verify_artifacts(source, rebuilt)


@pytest.mark.parametrize(
    ("path", "allowed"),
    [
        (".github/repository-mkp-release.json", True),
        ("alpha/src/info", True),
        ("alpha/src/info.json", True),
        ("alpha/README.md", True),
        ("alpha/alpha-1.0.0.mkp", True),
        ("alpha/alpha-1.0.0.mkp.sha256", True),
        ("alpha/src/plugin.py", False),
        ("unknown/unknown-1.0.0.mkp", False),
        ("../alpha/alpha-1.0.0.mkp", False),
        (".github/workflows/repository-mkp-ci.yml", False),
    ],
)
def test_generated_path_allowlist(path: str, allowed: bool) -> None:
    module = _load()
    assert module._allowed_generated_path(path, {"alpha"}) is allowed


def test_nul_path_decoder_preserves_newlines() -> None:
    module = _load()
    assert module._decode_nul_paths(b"alpha/README.md\0alpha/line\nbreak.mkp\0") == {
        "alpha/README.md",
        "alpha/line\nbreak.mkp",
    }


def test_release_config_must_be_finalized(tmp_path: Path) -> None:
    module = _load()
    path = tmp_path / ".github"
    path.mkdir()
    (path / "repository-mkp-release.json").write_text(
        json.dumps({"bump_versions": True, "completed": False}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="not finalized"):
        module.verify_release_config(tmp_path)


def _git(repository: Path, *arguments: str) -> bytes:
    return subprocess.run(
        ["git", *arguments],
        cwd=repository,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ).stdout


def _release_git_repository(repository: Path) -> tuple[Path, Path, set[str]]:
    """Create tracked release state, replacements, and ignored rebuild outputs."""
    repository.mkdir()
    tracked = {
        ".gitignore": "dist/\n",
        ".github/repository-mkp-release.json": '{"bump_versions": true, "completed": false}\n',
        "README.md": "Before release\n",
        "mkp_index.json": "[]\n",
        "alpha/src/info": "{'name': 'alpha', 'version': '0.9.0'}\n",
        "alpha/src/plugin.py": "# Unchanged executable source\n",
        "alpha/alpha-0.9.0.mkp": "old package\0",
        "alpha/alpha-0.9.0.mkp.sha256": "old checksum\n",
    }
    for relative, content in tracked.items():
        path = repository / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repository, "init", "--quiet")
    _git(repository, "add", "--all", "--", ".")
    _git(
        repository, "-c", "user.name=Release Test", "-c",
        "user.email=release@example.test", "commit", "--quiet", "-m", "Initial state",
    )
    replacements = {
        ".github/repository-mkp-release.json": '{"bump_versions": false, "completed": true}\n',
        "README.md": "Released package\n",
        "mkp_index.json": '["alpha/alpha-1.0.0.mkp"]\n',
        "alpha/src/info": "{'name': 'alpha', 'version': '1.0.0'}\n",
    }
    for relative, content in replacements.items():
        (repository / relative).write_text(content, encoding="utf-8")
    removed = {"alpha/alpha-0.9.0.mkp", "alpha/alpha-0.9.0.mkp.sha256"}
    for relative in removed:
        (repository / relative).unlink()
    source = _dist(repository / "dist/source", b"new package\0")
    rebuilt = _dist(repository / "dist/rebuilt", b"new package\0")
    archive = repository / "alpha/alpha-1.0.0.mkp"
    archive.write_bytes((source / "alpha/alpha-1.0.0.mkp").read_bytes())
    checksum = archive.with_name(archive.name + ".sha256")
    checksum.write_text(
        f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {archive.name}\n",
        encoding="utf-8",
    )
    added = {"alpha/alpha-1.0.0.mkp", "alpha/alpha-1.0.0.mkp.sha256"}
    return source, rebuilt, set(replacements) | removed | added


def _workflow_git_command(workflow_name: str, operation: str) -> list[str]:
    """Run the workflow's actual Git command instead of duplicating its pathspec."""
    workflow = SCRIPT.parents[1] / "workflows" / workflow_name
    text = workflow.read_text(encoding="utf-8")
    if workflow_name == "repository-mkp-ci.yml":
        text = text.split("\n  publication-dry-run:\n", maxsplit=1)[1]
    commands = [
        line.strip().removeprefix("run: ").partition(" > ")[0]
        for line in text.splitlines()
    ]
    matches = [command for command in commands if command.startswith(f"git {operation} ")]
    assert len(matches) == 1, (workflow_name, operation, matches)
    return shlex.split(matches[0])


@pytest.mark.parametrize(
    "workflow_name", ["repository-mkp-publication.yml", "repository-mkp-ci.yml"],
)
def test_workflow_stages_verified_release_with_real_git(
    tmp_path: Path, workflow_name: str,
) -> None:
    module = _load()
    repository = tmp_path / "repo"
    source, rebuilt, expected = _release_git_repository(repository)
    assert module.verify_release(repository, source, rebuilt) == (1, expected)
    staging = _workflow_git_command(workflow_name, "add")
    _git(repository, *staging[1:])
    staged = _git(repository, "diff", "--cached", "--name-only", "--no-renames", "-z", "HEAD")
    assert module._decode_nul_paths(staged) == expected
    assert _git(repository, "ls-files", "--", "dist") == b""
    assert _git(repository, "diff", "--name-only") == b""

    # The retained dry-run evidence must include new and removed binary artifacts.
    patch_command = _workflow_git_command("repository-mkp-ci.yml", "diff")
    patch = _git(repository, *patch_command[1:])
    assert b"b/alpha/alpha-1.0.0.mkp\nnew file mode " in patch
    assert b"b/alpha/alpha-0.9.0.mkp\ndeleted file mode " in patch
    assert b"GIT binary patch" in patch
    assert b"+Released package" in patch


@pytest.mark.parametrize("unexpected", ["alpha/src/plugin.py", "unexpected.txt"])
def test_real_git_release_verification_rejects_source_and_untracked_files(
    tmp_path: Path, unexpected: str,
) -> None:
    module = _load()
    repository = tmp_path / "repo"
    source, rebuilt, _ = _release_git_repository(repository)
    (repository / unexpected).write_text("Unexpected change\n", encoding="utf-8")
    with pytest.raises(ValueError, match="non-generated paths"):
        module.verify_release(repository, source, rebuilt)
    assert _git(repository, "diff", "--cached", "--name-only") == b""
