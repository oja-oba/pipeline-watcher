from research import detection

GITHUB_LOG = """2026-12-05T19:40:20.1Z ##[group]Run pytest -q
2026-12-05T19:40:21.2Z ....F.
2026-12-05T19:40:21.3Z E       AssertionError: assert 190.0 == 180.0
2026-12-05T19:40:21.3Z FAILED tests/test_cart.py::test_discount_total - AssertionError: assert 190.0 == 180.0
2026-12-05T19:40:21.4Z ##[error]Process completed with exit code 1."""


class FakeCI:
    def __init__(self, jobs, log="", error=None):
        self.jobs, self.log, self.error = jobs, log, error

    def failed_jobs(self, repo, run_id):
        if self.error:
            raise self.error
        return self.jobs

    def job_log_text(self, repo, job_id):
        return self.log


EVENT = {"provider": "github", "repo": "acme/shop-ci", "run_id": 1, "conclusion": "failure",
         "branch": "main", "commit": "1df8a58", "trigger": "push"}


def test_detects_job_step_excerpt_and_signature(monkeypatch):
    fake = FakeCI([{"id": 9, "name": "test", "failed_steps": ["Run pytest -q"], "failure_reason": None}], GITHUB_LOG)
    monkeypatch.setitem(detection.PROVIDERS, "github", fake)
    job_id, f, count = detection.detect(EVENT)
    assert count == 1 and job_id == 9 and f["failing_job"] == "test" and f["failing_step"] == "Run pytest -q"
    assert "2026-12-05T" not in f["log_excerpt"]  # timestamps stripped
    assert "AssertionError: assert 190.0 == 180.0" in f["log_excerpt"]
    assert f["error_signature"] == "E AssertionError: assert <num> == <num>"
    assert len(f["error_signature_hash"]) == 16 and f["detection_error"] is None


def test_same_failure_different_numbers_same_signature(monkeypatch):
    a = detection.signature(["E AssertionError: assert 190.0 == 180.0"])
    b = detection.signature(["E AssertionError: assert 7.5 == 3.0"])
    assert a[1] == b[1]


def test_gitlab_failed_status_becomes_failure_and_reason_is_kept(monkeypatch):
    fake = FakeCI([{"id": 3, "name": "test", "failed_steps": [], "failure_reason": "script_failure"}],
                  "\x1b[31;1mERROR: Job failed: exit code 1\x1b[0;m")
    monkeypatch.setitem(detection.PROVIDERS, "gitlab", fake)
    _, f, _ = detection.detect({**EVENT, "provider": "gitlab", "conclusion": "failed"})
    assert f["ci_conclusion"] == "failure" and f["ci_failure_reason"] == "script_failure"
    assert "\x1b" not in f["log_excerpt"]


def test_api_errors_are_recorded_not_raised(monkeypatch):
    monkeypatch.setitem(detection.PROVIDERS, "github", FakeCI([], error=RuntimeError("HTTP Error 404: Not Found")))
    job_id, f, _ = detection.detect(EVENT)
    assert job_id is None and "404" in f["detection_error"] and f["failing_job"] is None
