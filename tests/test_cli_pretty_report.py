"""Offline CLI `fbg report`: пути, коды ошибок и неизменность входов."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import NoReturn

import pytest

from fbg.cli import main as cli_main


@pytest.fixture(autouse=True)
def _forbid_browser_and_config(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*_args: object, **_kwargs: object) -> NoReturn:
        raise AssertionError("offline report не должен обращаться к config/browser")

    monkeypatch.setattr(cli_main, "BrowserSession", forbidden)
    monkeypatch.setattr(cli_main, "load_config", forbidden)
    monkeypatch.setattr(cli_main, "_probe_portal", forbidden)


def _report_payload(*, step_number: int = 1, step_type: str = "click") -> dict[str, object]:
    step = {
        "step_number": step_number,
        "step_type": step_type,
        "ready_wait_ms": 10.0,
        "action_dispatch_ms": 4.0,
        "harness_overhead_ms": 1.5,
        "duration_ms": 15.5,
        "recorded_duration_ms": None,
        "duration_delta_ms": None,
        "page_overrun_ms": 0.0,
    }
    return {
        "report_version": 2,
        "outcome": "completed",
        "wall_time_ms": 125.0,
        "started_at": "2026-11-20T10:15:30.123456+00:00",
        "reason": None,
        "aborted_iterations": 0,
        "iterations": [
            {
                "wall_ms": 120.0,
                "return_start_ms": 45.0,
                "steps": [step],
                "duration_ms": None,
                "recorded_duration_ms": None,
                "duration_delta_ms": None,
                "page_overrun_ms": 0.0,
            }
        ],
        "step_aggregates": [
            {
                "step_number": step_number,
                "step_type": step_type,
                "observations": 1,
                "min_ms": 15.5,
                "median_ms": 15.5,
                "p95_ms": 15.5,
            }
        ],
        "inter_iteration_overhead_ms": 5.0,
        "harness_overhead_ms": 1.5,
        "duration_ms": None,
        "recorded_duration_ms": None,
        "duration_delta_ms": None,
        "page_overrun_ms": 0.0,
        "env_profile": {
            "portal_profile": "dev",
            "portal_url": "https://portal.example",
            "browser_version": "Chrome/130",
            "mode": "headed",
            "machine": "Test machine",
            "python_version": "3.11.9",
        },
    }


def _scenario_payload(*, step_type: str = "click") -> dict[str, object]:
    step: dict[str, object] = {"id": str(uuid.uuid4()), "type": step_type}
    if step_type == "click":
        step["targets"] = [{"kind": "text", "value": 'Открыть <&"'}]
    elif step_type == "navigate":
        step["value"] = "/next"
    else:
        raise ValueError(step_type)
    return {
        "schema_version": 1,
        "start_path": "/index.html",
        "viewport": {"width": 800, "height": 600},
        "steps": [step],
    }


def _write_json(path: Path, payload: dict[str, object]) -> Path:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def test_default_output_is_offline_and_sources_are_byte_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    report_path = _write_json(tmp_path / "run.report.json", _report_payload())
    before = report_path.read_bytes()

    code = cli_main.main(["report", str(report_path)])

    output = tmp_path / "run.report.html"
    captured = capsys.readouterr()
    assert code == 0
    assert output.is_file()
    assert f"HTML-отчёт: {output}" in captured.out
    assert captured.err == ""
    assert "подпись сценария не задана" in output.read_text(encoding="utf-8")
    assert report_path.read_bytes() == before


def test_explicit_scenario_and_output_create_parents_and_escaped_labels(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report_path = _write_json(tmp_path / "report.json", _report_payload())
    scenario_path = _write_json(tmp_path / "scenario.json", _scenario_payload())
    report_before = report_path.read_bytes()
    scenario_before = scenario_path.read_bytes()
    output = tmp_path / "nested" / "pretty.html"

    code = cli_main.main(
        [
            "report",
            str(report_path),
            "--scenario",
            str(scenario_path),
            "--output",
            str(output),
        ]
    )

    assert code == 0
    assert str(output) in capsys.readouterr().out
    rendered = output.read_text(encoding="utf-8")
    assert "text: Открыть &lt;&amp;&quot;" in rendered
    assert "text: Открыть <&\"" not in rendered
    assert report_path.read_bytes() == report_before
    assert scenario_path.read_bytes() == scenario_before


@pytest.mark.parametrize("invalid", ["report", "scenario"])
def test_invalid_json_returns_2_without_output(
    invalid: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report_path = _write_json(tmp_path / "report.json", _report_payload())
    scenario_path = _write_json(tmp_path / "scenario.json", _scenario_payload())
    invalid_path = report_path if invalid == "report" else scenario_path
    invalid_path.write_text("{broken", encoding="utf-8")
    before = invalid_path.read_bytes()
    other_path = scenario_path if invalid == "report" else report_path
    other_before = other_path.read_bytes()
    output = tmp_path / "result.html"

    code = cli_main.main(
        [
            "report",
            str(report_path),
            "--scenario",
            str(scenario_path),
            "--output",
            str(output),
        ]
    )

    captured = capsys.readouterr()
    assert code == 2
    assert "Контракт отклонён" in captured.err
    assert "некорректный JSON" in captured.err
    assert not output.exists()
    assert invalid_path.read_bytes() == before
    assert other_path.read_bytes() == other_before


@pytest.mark.parametrize("mismatch", ["number", "type"])
def test_scenario_mismatch_returns_2_without_new_html(
    mismatch: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report_path = _write_json(
        tmp_path / "report.json",
        _report_payload(
            step_number=2 if mismatch == "number" else 1,
            step_type="click" if mismatch == "number" else "navigate",
        ),
    )
    scenario_path = _write_json(tmp_path / "scenario.json", _scenario_payload())
    report_before = report_path.read_bytes()
    scenario_before = scenario_path.read_bytes()
    output = tmp_path / "mismatch.html"

    code = cli_main.main(
        [
            "report",
            str(report_path),
            "--scenario",
            str(scenario_path),
            "--output",
            str(output),
        ]
    )

    captured = capsys.readouterr()
    assert code == 2
    assert "Контракт отклонён" in captured.err
    expected = "отсутствует в сценарии" if mismatch == "number" else "не совпадает"
    assert expected in captured.err
    assert not output.exists()
    assert report_path.read_bytes() == report_before
    assert scenario_path.read_bytes() == scenario_before


def test_missing_input_returns_2_without_default_html(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report_path = tmp_path / "absent.json"

    code = cli_main.main(["report", str(report_path)])

    assert code == 2
    assert "Файлы:" in capsys.readouterr().err
    assert not (tmp_path / "absent.html").exists()


def test_output_io_failure_returns_2_and_does_not_claim_success(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report_path = _write_json(tmp_path / "report.json", _report_payload())
    before = report_path.read_bytes()
    output = tmp_path / "is-a-directory.html"
    output.mkdir()

    code = cli_main.main(
        ["report", str(report_path), "--output", str(output)]
    )

    captured = capsys.readouterr()
    assert code == 2
    assert "Файлы:" in captured.err
    assert "HTML-отчёт:" not in captured.out
    assert report_path.read_bytes() == before


def test_output_cannot_overwrite_an_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report_path = _write_json(tmp_path / "report.json", _report_payload())
    before = report_path.read_bytes()

    code = cli_main.main(
        ["report", str(report_path), "--output", str(report_path)]
    )

    assert code == 2
    assert "не должен совпадать" in capsys.readouterr().err
    assert report_path.read_bytes() == before


@pytest.mark.parametrize("linked_input", ["report", "scenario"])
def test_output_cannot_overwrite_hard_linked_input(
    linked_input: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report_path = _write_json(tmp_path / "report.json", _report_payload())
    scenario_path = _write_json(tmp_path / "scenario.json", _scenario_payload())
    report_before = report_path.read_bytes()
    scenario_before = scenario_path.read_bytes()
    output = tmp_path / "linked-output.html"
    source = report_path if linked_input == "report" else scenario_path
    output.hardlink_to(source)

    code = cli_main.main(
        [
            "report",
            str(report_path),
            "--scenario",
            str(scenario_path),
            "--output",
            str(output),
        ]
    )

    captured = capsys.readouterr()
    assert code == 2
    assert "не должен совпадать" in captured.err
    assert "HTML-отчёт:" not in captured.out
    assert report_path.read_bytes() == report_before
    assert scenario_path.read_bytes() == scenario_before


def test_escaped_surrogate_returns_2_without_success_or_input_change(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = _report_payload()
    payload["reason"] = chr(0xD800)
    report_path = tmp_path / "surrogate.json"
    report_path.write_text(json.dumps(payload, ensure_ascii=True), encoding="utf-8")
    before = report_path.read_bytes()

    code = cli_main.main(["report", str(report_path)])

    captured = capsys.readouterr()
    assert code == 2
    assert "Файлы:" in captured.err
    assert "HTML-отчёт:" not in captured.out
    assert report_path.read_bytes() == before
