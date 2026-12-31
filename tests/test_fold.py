from research import decision_log
from research.fold import fold, load_records, to_dataframe


def test_one_row_per_episode_latest_wins(isolated):
    common = dict(provider="github", repo="acme/shop-ci", run_id=1)
    decision_log.write("proposed", **common, action="retry", action_detail="re-run", autonomy_mode="approval_required",
                       policy_rule="default.retry_needs_approval", requires_approval=True, sent_at=None)
    decision_log.write("decided", **common, decision="rejected", response_seconds=42.0, edited_action=None,
                       edited_detail=None, reason="first answer", decided_by="maintainer")
    decision_log.write("decided", **common, decision="approved", response_seconds=60.0, edited_action=None,
                       edited_detail=None, reason=None, decided_by="maintainer")
    decision_log.write("annotated", provider="gitlab", repo="acme-group/shop-ci", run_id=2,
                       reason="runner was down", refers_to="decided")
    rows = fold(load_records(isolated / "data"))
    assert len(rows) == 2
    row = next(r for r in rows if r["platform"] == "github_actions")
    assert row["proposed_action"] == "retry" and row["decided_decision"] == "approved"
    assert row["decided_count"] == 2 and row["last_step"] == "decided"
    df = to_dataframe(rows)
    assert set(df["platform"]) == {"github_actions", "gitlab_ci"}
