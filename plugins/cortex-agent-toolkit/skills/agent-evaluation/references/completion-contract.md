# Evaluation Completion Contract

Before launching, record the actual run name, agent version/spec identity, dataset snapshot, expected question IDs, and selected metrics. Construct expected question/metric pairs from that snapshot, excluding only deliberately inapplicable metrics recorded before launch.

<!-- agent-ground-truth-check -->
The dataset snapshot is the `<EVAL_TABLE>_RESOLVED` table that `agent-ground-truth-check` built for the run: record its `resolve.epoch`, the pre mode, and any `--exclude` IDs. Excluded IDs are not expected questions. Two runs are compared only when they share an epoch. After terminal COMPLETED, run `gt_check.py post` (Phase 5.0). The run record must include the post summary: `decision` (`CLEAN` / `GT_ISSUES` / `BLOCKED`), class counts from `report.classes`, raw and adjusted scores from `report.scores` (always record both; never replace raw with adjusted), and the ground-truth repair list (`gt_wrong_test_ids`). Post results are also recorded in `<EVAL_TABLE>_GT_ISSUES` with `SOURCE = 'post'` and `RUN_NAME`.
<!-- /agent-ground-truth-check -->

Poll `EXECUTE_AI_EVALUATION('STATUS', ...)` using the same run name and config path as START. Metric-row counts are progress indicators only, never proof of completion. Stop on FAILED/CANCELLED; bound polling by the run's configured timeout and retain partial results for diagnosis only.

After terminal COMPLETED, normalize results using the actual metric-specific score fields. Tool metrics may require explanation parsing; do not silently turn missing values into zero. Confirm successful scoring from returned status/error evidence, not merely a non-null metric name. Join result identities back to the frozen question IDs; do not substitute row numbers or silently collapse duplicate questions.

Write a local JSON payload for `skills/agent-evaluation/scripts/check_eval_completion.py`:

```json
{
  "status": "COMPLETED",
  "expected": [["q1", "answer_correctness"]],
  "records": [{"question_id": "q1", "metric": "answer_correctness", "score": 0.9, "success": true, "error": null}]
}
```

These are toolkit-normalized fields, not assumed Snowflake output columns. Invoke the script with the payload's absolute path. Only exit code 0 and `ready: true` permit aggregation, tournament selection, or acceptance. Missing, duplicate, unexpected, invalid, or failed results block that handoff. Check every parallel run independently. Do not retry by deleting dataset state while another run may still be using it.
