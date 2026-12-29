from __future__ import annotations

from typing import cast

from autopilot.runner import agent as agent_module
from autopilot.runner.agent import RunnerAgent
from autopilot.runner.client import PlatformClient
from autopilot.runner.contract import JobOut, JobResultIn, JobStatus, ReportIndex


class _ReportClient:
    def __init__(
        self, job: JobOut, *, fail_upload: bool = False, fail_complete: bool = False
    ) -> None:
        self.job = job
        self.fail_upload = fail_upload
        self.fail_complete = fail_complete
        self.fail_evidence = False
        self.calls: list[str] = []
        self.result: JobResultIn | None = None
        self.claims: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    @staticmethod
    def heartbeat(_body) -> dict:
        return {}

    def claim(self, _runner_id: str, *, wait_sec: int = 0) -> JobOut:
        return self.job

    def mark_running(self, _job_id: str, _runner_id: str, *, claimed_at: str = "") -> JobOut:
        self.calls.append("running")
        self.claims.append(claimed_at)
        return self.job

    def upload_report(
        self, _job_id: str, _runner_id: str, _path: str, *, claimed_at: str = ""
    ) -> dict:
        self.calls.append("report")
        self.claims.append(claimed_at)
        if self.fail_upload:
            raise OSError("network down")
        return {}

    def upload_result_json(
        self, _job_id: str, _runner_id: str, _path: str, *, claimed_at: str = ""
    ) -> dict:
        self.calls.append("result")
        self.claims.append(claimed_at)
        return {}

    def upload_evidence_zip(
        self, _job_id: str, _runner_id: str, _path: str, *, claimed_at: str = ""
    ) -> dict:
        self.calls.append("evidence")
        self.claims.append(claimed_at)
        if self.fail_evidence:
            raise OSError("evidence unavailable")
        return {}

    def nack(
        self, _job_id: str, _runner_id: str, *, reason: str = "", claimed_at: str = ""
    ) -> dict:
        self.calls.append("nack")
        self.claims.append(claimed_at)
        self.nack_reason = reason
        return {}

    def complete(
        self, _job_id: str, _runner_id: str, _result: JobResultIn, *, claimed_at: str = ""
    ) -> JobOut:
        self.calls.append("complete")
        self.claims.append(claimed_at)
        if self.fail_complete:
            raise OSError("temporarily unavailable")
        self.result = _result
        return self.job


def _run_with_report(tmp_path, monkeypatch, *, fail_upload: bool, fail_complete: bool = False,
                     fail_evidence: bool = False, error: str = ""):
    report_dir = tmp_path / "mc-report-delivery"
    report_dir.mkdir()
    report_path = report_dir / "report.html"
    report_path.write_text("<html>ok</html>", encoding="utf-8")
    (report_dir / "result.json").write_text("{}", encoding="utf-8")
    (report_dir / "evidence.zip").touch()
    job = JobOut(id="job-1", name="job", status=JobStatus.CLAIMED, claimed_at="2026-11-22T08:00:00Z")
    result = JobResultIn(
        status=JobStatus.FAILED if error else JobStatus.SUCCEEDED,
        report=ReportIndex(report_path=str(report_path)),
        error=error,
    )
    monkeypatch.setattr(agent_module, "execute_job", lambda *_a, **_kw: result)
    monkeypatch.setenv("MC_RUNNER_STATE_DIR", str(tmp_path / "runner-state"))
    monkeypatch.setattr(agent_module.tempfile, "gettempdir", lambda: str(tmp_path))
    runner = RunnerAgent("http://platform", runner_id="runner-1")
    monkeypatch.setattr(runner, "_heartbeat_once", lambda _client: None)
    monkeypatch.setattr(runner, "_ensure_exec_heartbeat", lambda: None)
    report_stub = _ReportClient(job, fail_upload=fail_upload, fail_complete=fail_complete)
    report_stub.fail_evidence = fail_evidence
    # Each claimed job now owns a client in its worker thread.  Keep both
    # claim and delivery requests on this local stub, with no device/network IO.
    monkeypatch.setattr(agent_module, "PlatformClient", lambda *_a, **_kw: report_stub)
    client = cast(PlatformClient, report_stub)

    assert runner.run_once(client) is True
    worker = runner._job_threads[job.id]
    worker.join(timeout=5)
    assert not worker.is_alive(), "report delivery worker did not finish"
    assert not runner._slots.has_any()
    return report_stub, report_dir


def test_runner_uploads_report_before_complete_and_cleans_success(tmp_path, monkeypatch):
    client, report_dir = _run_with_report(tmp_path, monkeypatch, fail_upload=False)
    assert client.calls == ["running", "report", "result", "evidence", "complete"]
    assert client.result is not None
    assert client.result.status == JobStatus.SUCCEEDED
    assert client.claims == [client.job.claimed_at] * 5
    assert not report_dir.exists()


def test_runner_retains_local_report_when_upload_fails(tmp_path, monkeypatch):
    client, report_dir = _run_with_report(tmp_path, monkeypatch, fail_upload=True)
    assert client.calls == ["running", "report", "report", "report", "complete"]
    assert client.result is not None
    assert client.result.status == JobStatus.FAILED
    assert "本地文件已保留" in client.result.error
    assert report_dir.exists()


def test_runner_completes_device_offline_result_without_uploading_report(tmp_path, monkeypatch):
    client, report_dir = _run_with_report(
        tmp_path, monkeypatch, fail_upload=False, error="device_offline: device disconnected",
    )
    assert client.calls == ["running", "complete"]
    assert client.result is not None and client.result.status == JobStatus.FAILED
    assert client.result.error.startswith("device_offline:")
    assert client.result.report is None
    assert (report_dir / "report.html").is_file()


def test_runner_replays_unacknowledged_result_after_restart(tmp_path, monkeypatch):
    client, report_dir = _run_with_report(
        tmp_path, monkeypatch, fail_upload=False, fail_complete=True
    )
    assert report_dir.exists()
    restarted = RunnerAgent("http://platform", runner_id="runner-1")
    assert len(list(restarted._result_directory.glob("*.json"))) == 1

    client.fail_complete = False
    restarted._retry_pending_results(cast(PlatformClient, client))
    assert client.calls == ["running", "report", "result", "evidence", "complete", "complete"]
    assert client.claims[-1] == client.job.claimed_at
    assert client.result is not None and client.result.status == JobStatus.SUCCEEDED
    assert not list(restarted._result_directory.glob("*.json"))
    assert not report_dir.exists()


def test_runner_stop_cancels_active_job_and_drains_completion(tmp_path, monkeypatch):
    from threading import Event

    started = Event()
    job = JobOut(id="job-stopping", name="job", status=JobStatus.CLAIMED, claimed_at="2026-11-22T08:00:00Z")
    report_stub = _ReportClient(job)
    monkeypatch.setenv("MC_RUNNER_STATE_DIR", str(tmp_path))
    agent = RunnerAgent("http://platform", runner_id="runner-stop")
    monkeypatch.setattr(agent, "_heartbeat_once", lambda _client: None)
    monkeypatch.setattr(agent, "_ensure_exec_heartbeat", lambda: None)
    monkeypatch.setattr(agent_module, "PlatformClient", lambda *_args, **_kwargs: report_stub)

    def execute(_job, _client, *, cancel_event):
        started.set()
        if not cancel_event.wait(2):
            raise OSError("stop signal not delivered")
        return JobResultIn(status=JobStatus.FAILED, error="cancelled during shutdown")

    monkeypatch.setattr(agent_module, "execute_job", execute)
    client = cast(PlatformClient, report_stub)
    assert agent.run_once(client)
    assert started.wait(2)
    agent.drain_jobs()
    assert report_stub.calls == ["running", "nack"]
    assert "shutting down" in getattr(report_stub, "nack_reason", "")
    assert not agent.run_once(client)
    assert not agent._slots.has_any()


def test_empty_project_fails_in_terminal_result_and_report(tmp_path, monkeypatch):
    import json
    from pathlib import Path
    from autopilot.runner.execute import execute_job

    monkeypatch.setattr(agent_module.tempfile, "tempdir", str(tmp_path))
    project = tmp_path / "empty"
    project.mkdir()
    job = JobOut(id="empty", name="empty", status=JobStatus.CLAIMED, project_dir=str(project), platform="http")
    result = execute_job(job)
    assert result.status == JobStatus.FAILED
    assert "没有执行任何用例" in (result.error or "")
    assert result.report is not None and result.report.total == 0
    report_path = Path(result.report.report_path)
    assert report_path.is_file()
    payload = json.loads(report_path.with_name("result.json").read_text(encoding="utf-8"))
    assert payload["status"] == "failed"
    assert payload["cases"] == []


def test_runner_executes_pinned_artifact_even_with_existing_local_directory(tmp_path, monkeypatch):
    import json
    from pathlib import Path
    from autopilot.model.serializer import save_testcase
    from autopilot.model.testcase import TestCase
    from autopilot.runner.execute import execute_job

    monkeypatch.setattr(agent_module.tempfile, "tempdir", str(tmp_path))
    project = tmp_path / "local"
    project.mkdir()
    save_testcase(TestCase(name="unpublished local case"), str(project / "case.tc.yaml"))
    job = JobOut(id="pinned", name="source", status=JobStatus.CLAIMED, project_dir=str(project),
                 artifact_id="published", platform="http")

    def download(artifact_id, destination):
        assert artifact_id == "published"
        save_testcase(TestCase(name="published case"), str(Path(destination) / "case.tc.yaml"))
        return destination

    with PlatformClient("http://localhost") as client:
        monkeypatch.setattr(client, "download_artifact", download)
        result = execute_job(job, client)
    assert result.status == JobStatus.SUCCEEDED and result.report is not None
    payload = json.loads(Path(result.report.report_path).with_name("result.json").read_text(encoding="utf-8"))
    assert [item["name"] for item in payload["cases"]] == ["published case"]


def test_evidence_replayed_after_restart_preserves_execution_status(tmp_path, monkeypatch):
    client, report_dir = _run_with_report(tmp_path, monkeypatch, fail_upload=False, fail_evidence=True)
    assert client.result is not None and client.result.status == JobStatus.SUCCEEDED
    assert "证据包" in (client.result.log or "")
    assert (report_dir / "evidence.zip").is_file()
    assert len(list(tmp_path.rglob("*.evidence"))) == 1

    client.calls.clear()
    client.claims.clear()
    client.fail_evidence = False
    restarted = RunnerAgent("http://platform", runner_id="runner-1")
    restarted._retry_pending_results(cast(PlatformClient, client))
    restarted._retry_pending_evidence(cast(PlatformClient, client))
    assert client.calls == ["evidence"]
    assert client.claims == [client.job.claimed_at]
    assert not list(tmp_path.rglob("*.evidence"))
    assert not report_dir.exists()
