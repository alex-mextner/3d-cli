"""CLI contract without a printer, a camera or any machine writes."""

from .workflow_helper import run_cli


def test_inspection_help_has_explicit_permission_and_job_identity(tmp_path):
    result = run_cli(tmp_path, "vision-inspect", "--help")
    assert result.returncode == 0, result.stderr
    assert "--offsets" in result.stdout and "--pause" in result.stdout
    assert "--job" in result.stdout and "--yes" in result.stdout


def test_inspection_unknown_printer_refuses_without_motion(tmp_path):
    result = run_cli(
        tmp_path, "vision-inspect", "not-a-printer", "--out", str(tmp_path / "capture")
    )
    assert result.returncode != 0
    assert not (tmp_path / "capture").exists()
