"""Per-job log pruning tests.

The global log (app.log) is capped by rotation, but per-job logs
(data/logs/<job>.log + <job>.jsonl) were never deleted — not even
when the job was cleared. prune_job_logs() caps them: an orphaned
pair (no job record left in data/jobs/) older than 30 days is
deleted; logs for jobs that still exist are never deleted,
however old; and anything that is not a job log is never touched.
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cadence_logging as flog

DAY = 86400


def _data(tmp_path):
    """A data dir with logs/ and jobs/ present."""
    data = tmp_path / "data"
    (data / "logs").mkdir(parents=True)
    (data / "jobs").mkdir(parents=True)
    return str(data)


def _log_file(data, name, age_days):
    path = os.path.join(data, "logs", name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("line\n")
    old = time.time() - age_days * DAY
    os.utime(path, (old, old))
    return path


def _job_record(data, job_id):
    path = os.path.join(data, "jobs", f"{job_id}.json")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write('{"id": "%s"}' % job_id)
    return path


def test_old_orphaned_pair_deleted(tmp_path):
    data = _data(tmp_path)
    _log_file(data, "abc123.log", 40)
    _log_file(data, "abc123.jsonl", 40)
    result = flog.prune_job_logs(data)
    assert result["deleted_count"] == 2
    assert sorted(result["deleted"]) == ["abc123.jsonl", "abc123.log"]
    assert not os.path.exists(os.path.join(data, "logs", "abc123.log"))
    assert not os.path.exists(os.path.join(data, "logs", "abc123.jsonl"))


def test_recent_orphaned_pair_kept(tmp_path):
    data = _data(tmp_path)
    _log_file(data, "def456.log", 0)
    _log_file(data, "def456.jsonl", 0)
    result = flog.prune_job_logs(data)
    assert result["deleted"] == []
    assert result["deleted_count"] == 0
    assert result["kept"] == 2
    assert os.path.exists(os.path.join(data, "logs", "def456.log"))
    assert os.path.exists(os.path.join(data, "logs", "def456.jsonl"))


def test_old_logs_for_existing_job_never_deleted(tmp_path):
    data = _data(tmp_path)
    _job_record(data, "ghi789")
    _log_file(data, "ghi789.log", 400)
    _log_file(data, "ghi789.jsonl", 400)
    result = flog.prune_job_logs(data)
    assert result["deleted"] == []
    assert result["kept"] == 2
    assert os.path.exists(os.path.join(data, "logs", "ghi789.log"))
    assert os.path.exists(os.path.join(data, "logs", "ghi789.jsonl"))


def test_only_the_pair_is_touched(tmp_path):
    data = _data(tmp_path)
    _log_file(data, "old999.log", 40)
    _log_file(data, "old999.jsonl", 40)
    # Global log, its rotations, and anything else — old, but never
    # a job log, so never deleted.
    _log_file(data, "app.log", 400)
    _log_file(data, "app.log.1", 400)
    _log_file(data, "notes.txt", 400)
    _log_file(data, "bad name.log", 400)
    result = flog.prune_job_logs(data)
    assert sorted(result["deleted"]) == ["old999.jsonl", "old999.log"]
    for name in ("app.log", "app.log.1", "notes.txt", "bad name.log"):
        assert os.path.exists(os.path.join(data, "logs", name)), name


def test_missing_dirs_are_noop(tmp_path):
    data = str(tmp_path / "data")
    # Neither logs/ nor jobs/ exists.
    assert flog.prune_job_logs(data) == {
        "deleted": [], "deleted_count": 0, "kept": 0}
    # logs/ exists but jobs/ does not — still a no-op, not an error.
    os.makedirs(os.path.join(data, "logs"))
    _log_file(data, "orphan.log", 400)
    assert flog.prune_job_logs(data) == {
        "deleted": [], "deleted_count": 0, "kept": 0}
    assert os.path.exists(os.path.join(data, "logs", "orphan.log"))


def test_summary_reports_deleted_and_kept(tmp_path):
    data = _data(tmp_path)
    _log_file(data, "gone1.log", 40)
    _log_file(data, "gone1.jsonl", 40)
    _log_file(data, "fresh2.log", 0)
    _job_record(data, "alive3")
    _log_file(data, "alive3.log", 40)
    result = flog.prune_job_logs(data)
    assert result["deleted"] == ["gone1.jsonl", "gone1.log"]
    assert result["deleted_count"] == 2
    assert result["kept"] == 2  # fresh2.log + alive3.log


def test_half_aged_pair_only_old_half_deleted(tmp_path):
    data = _data(tmp_path)
    _log_file(data, "half4.log", 40)
    _log_file(data, "half4.jsonl", 0)
    result = flog.prune_job_logs(data)
    assert result["deleted"] == ["half4.log"]
    assert not os.path.exists(os.path.join(data, "logs", "half4.log"))
    assert os.path.exists(os.path.join(data, "logs", "half4.jsonl"))


def test_health_report_alone_does_not_keep_log(tmp_path):
    data = _data(tmp_path)
    # A <id>-health.json with no <id>.json: the job record is gone,
    # so the log is unreachable from the UI and counts as orphaned.
    health = os.path.join(data, "jobs", "solo5-health.json")
    with open(health, "w", encoding="utf-8") as fh:
        fh.write("{}")
    _log_file(data, "solo5.log", 40)
    _log_file(data, "solo5.jsonl", 40)
    result = flog.prune_job_logs(data)
    assert result["deleted_count"] == 2
    assert not os.path.exists(os.path.join(data, "logs", "solo5.log"))
