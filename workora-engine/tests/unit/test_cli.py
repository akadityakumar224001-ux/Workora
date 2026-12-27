"""Unit tests for the minimal foundation CLI."""

import io
import json
import os
import subprocess
import sys
from pathlib import Path

from workora_engine.cli.main import main
from workora_engine.core.version import ENGINE_NAME, ENGINE_VERSION, SCHEMA_VERSION

_PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_cli_version_command() -> None:
    out = io.StringIO()
    err = io.StringIO()
    code = main(["version"], stdout=out, stderr=err)
    assert code == 0
    payload = json.loads(out.getvalue())
    assert payload == {
        "engine": ENGINE_NAME,
        "engine_version": ENGINE_VERSION,
        "schema_version": SCHEMA_VERSION,
    }


def test_cli_validate_config_is_deterministic() -> None:
    engine_cfg = str(_PROJECT_ROOT / "config" / "engine.json")
    limits_cfg = str(_PROJECT_ROOT / "config" / "limits.json")

    out1 = io.StringIO()
    out2 = io.StringIO()
    assert (
        main(["validate-config", "--engine", engine_cfg, "--limits", limits_cfg], stdout=out1) == 0
    )
    assert (
        main(["validate-config", "--engine", engine_cfg, "--limits", limits_cfg], stdout=out2) == 0
    )

    p1 = json.loads(out1.getvalue())
    p2 = json.loads(out2.getvalue())
    assert p1["valid"] is True
    assert p1["limits_validated"] is True
    assert p1["config_fingerprint"] == p2["config_fingerprint"]


def test_cli_validate_config_invalid_returns_safe_error(tmp_path: Path) -> None:
    bad_cfg = tmp_path / "bad.json"
    bad_cfg.write_text('{"unknown": 1}', encoding="utf-8")

    out = io.StringIO()
    err = io.StringIO()
    code = main(["validate-config", "--engine", str(bad_cfg)], stdout=out, stderr=err)
    assert code == 1
    payload = json.loads(out.getvalue())
    assert payload["valid"] is False
    assert payload["error"]["code"] == "CONFIGURATION_ERROR"
    assert str(bad_cfg) not in payload["error"]["message"]


def test_cli_statuses_and_bad_args() -> None:
    out = io.StringIO()
    assert main(["statuses"], stdout=out) == 0
    data = json.loads(out.getvalue())
    assert "COMPLETED" in data["terminal_statuses"]
    assert "RUNNING" in data["transitions"]

    assert main(["nonexistent-command"]) == 2


def test_python_module_entrypoint() -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(_PROJECT_ROOT / "src")
    proc = subprocess.run(
        [sys.executable, "-m", "workora_engine", "version"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0
    assert json.loads(proc.stdout)["engine_version"] == ENGINE_VERSION
