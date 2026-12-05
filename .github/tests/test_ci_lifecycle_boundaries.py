"""Regression contracts for the mixed MKP and S2D validation workflows."""

from hashlib import sha256
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
EXPR = "$" + "{{ "


def _concurrency(source: str) -> str:
    """Return one top-level concurrency block, rejecting duplicate groups."""
    assert len(re.findall(r"(?m)^\s*concurrency:\s*$", source)) == 1
    return source.split("\nconcurrency:\n", maxsplit=1)[1].split("\n\n", maxsplit=1)[0]


def test_mkp_package_and_publication_evidence_remains_independent() -> None:
    """Independent main, PR, manual and retry runs cannot supersede each other."""
    source = (WORKFLOWS / "repository-mkp-ci.yml").read_text(encoding="utf-8")
    expected = (
        "  group: repository-mkp-ci-"
        + EXPR + "github.event_name }}-"
        + EXPR + "github.run_id }}-"
        + EXPR + "github.run_attempt }}\n"
        "  cancel-in-progress: false"
    )
    assert _concurrency(source) == expected


def test_s2d_cancellation_is_limited_to_initial_local_pr_validation() -> None:
    """External forks, retries and manual runs cannot enter the local PR group."""
    path = ".github/workflows/s2d-hci-windows-ci.yml"
    source = (ROOT / path).read_text(encoding="utf-8")
    key = sha256(path.encode()).hexdigest()[:16]
    guard = (
        "github.event_name == 'pull_request' && "
        "github.event.pull_request.head.repo.full_name == github.repository && "
        "github.event.pull_request.base.repo.full_name == github.repository && "
        "github.run_attempt == 1"
    )
    expected = (
        f"  group: ci-lifecycle-{key}-" + EXPR + guard
        + " && format('pr-{0}', github.event.pull_request.number) || "
        "format('run-{0}-{1}', github.run_id, github.run_attempt) }}\n"
        "  cancel-in-progress: " + EXPR + guard + " }}"
    )
    assert _concurrency(source) == expected
    assert "runs-on: windows-2025" in source
    assert "shell: powershell" in source
