import os
from pathlib import Path
import re
import subprocess
import sys

import pytest


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = REPOSITORY_ROOT / "backend"
WORKFLOW_PATH = REPOSITORY_ROOT / ".github" / "workflows" / "daily-ingestion.yml"


def _workflow_run_block(step_name: str) -> str:
    workflow = WORKFLOW_PATH.read_text(encoding="utf-8")
    step = re.search(
        rf"(?ms)^      - name: {re.escape(step_name)}\r?\n(.*?)(?=^      - name:|\Z)",
        workflow,
    )
    assert step is not None, f"workflow step not found: {step_name}"
    step_lines = step.group(1).splitlines()
    run_line = next(
        (index for index, line in enumerate(step_lines) if line == "        run: |"),
        None,
    )
    assert run_line is not None, f"run block not found in step: {step_name}"
    run_lines = []
    for line in step_lines[run_line + 1 :]:
        if line.strip() and not line.startswith(" " * 10):
            break
        run_lines.append(line[10:] if line.startswith(" " * 10) else "")
    return "\n".join(run_lines)


def _validator_code() -> str:
    shell_script = _workflow_run_block("Validate ingestion inputs").rstrip("\n")
    match = re.fullmatch(r"python - <<'PY'\n(.*?)\nPY", shell_script, re.DOTALL)
    assert match is not None, "validation step must execute its embedded Python heredoc"
    return match.group(1)


def _run_validator(mode: str, districts: str, days_back: str) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    environment.update(
        INGESTION_MODE=mode,
        INGESTION_DISTRICTS=districts,
        INGESTION_DAYS_BACK=days_back,
    )
    return subprocess.run(
        [sys.executable, "-c", _validator_code()],
        cwd=BACKEND_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("mode", "districts", "days_back"),
    [
        ("daily", "Palakkad,Thrissur,Ernakulam", "30"),
        ("backfill", "Palakkad", "1"),
        ("backfill", " Palakkad , Wayanad ", "365"),
    ],
)
def test_workflow_validator_accepts_valid_inputs(mode: str, districts: str, days_back: str) -> None:
    result = _run_validator(mode, districts, days_back)

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("mode", "districts", "days_back"),
    [
        ("not-a-mode", "Palakkad", "30"),
        ("daily; touch marker", "Palakkad", "30"),
        ("", "Palakkad", "30"),
        ("daily", "Palakkad,Unknown", "30"),
        ("daily", "Palakkad,,Ernakulam", "30"),
        ("daily", "Palakkad,", "30"),
        ("daily", "Palakkad", "30; touch marker"),
        ("daily", "Palakkad", "-1"),
        ("daily", "Palakkad", "1.5"),
        ("daily", "Palakkad", "0"),
        ("daily", "Palakkad", "366"),
    ],
)
def test_workflow_validator_rejects_invalid_or_injected_inputs(
    mode: str, districts: str, days_back: str
) -> None:
    result = _run_validator(mode, districts, days_back)

    assert result.returncode != 0


@pytest.mark.parametrize(
    ("variable", "payload"),
    [
        ("INGESTION_MODE", "daily; touch command-was-executed"),
        ("INGESTION_DISTRICTS", "Palakkad; touch command-was-executed"),
        ("INGESTION_DAYS_BACK", "30; touch command-was-executed"),
        ("INGESTION_MODE", "daily$(touch command-was-executed)"),
    ],
)
def test_worker_passes_shell_metacharacters_as_literal_arguments(
    tmp_path: Path, variable: str, payload: str
) -> None:
    worker_script = _workflow_run_block("Run Ingestion Worker")
    assert worker_script.startswith("python scripts/run_daily_ingestion.py ")
    worker_script = worker_script.replace(
        "python scripts/run_daily_ingestion.py",
        "printf '%s\\n'",
        1,
    )

    environment = os.environ.copy()
    environment.update(
        INGESTION_MODE="daily",
        INGESTION_DISTRICTS="Palakkad",
        INGESTION_DAYS_BACK="30",
    )
    environment[variable] = payload
    result = subprocess.run(
        ["bash", "-c", worker_script],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "--mode",
        environment["INGESTION_MODE"],
        "--districts",
        environment["INGESTION_DISTRICTS"],
        "--days-back",
        environment["INGESTION_DAYS_BACK"],
    ]
    assert not (tmp_path / "command-was-executed").exists()
