"""Query review (decision 0023): the query tag, attribution of history records to datasets, and the flag rules.

No network: history records are built by hand."""
from types import SimpleNamespace

from portal import data
from portal.registry import load_all
from scripts.query_review import (GIB, MIB, Match, Run, Targets, Thresholds, attribute, flags, pct, pruning_pct,
                                  render, targets_for)

DAILY = "-- Trips per day across the whole sample, with fares and distance, for the date range picked.\n" \
        "-- One row per day.\nSELECT to_date(tpep_pickup_datetime) AS day, count(*) AS trips\n" \
        "FROM samples.nyctaxi.trips\nWHERE to_date(tpep_pickup_datetime) BETWEEN :date_from AND :date_to\nGROUP BY 1"
ZIP = "-- Busiest ZIP codes for pickups or dropoffs, top ten each, for the date range picked.\n-- Trips and fares.\n"
TARGETS = {
    "city-trips/daily": DAILY,
    "city-trips/pickups": ZIP + "SELECT pickup_zip AS zip, count(*) AS trips FROM samples.nyctaxi.trips GROUP BY 1",
    "city-trips/dropoffs": ZIP + "SELECT dropoff_zip AS zip, count(*) AS trips FROM samples.nyctaxi.trips GROUP BY 1",
}


# --- the tag --------------------------------------------------------------------------------------------------------

def test_tag_is_one_comment_line_and_cannot_close_early():
    assert data.query_tag("city-trips/daily", "prod") == "/* lakeboard:city-trips/daily prod */"
    assert data.query_tag("x*/ DROP TABLE t; /*", "prod") == "/* lakeboard:x/DROPTABLEt/ prod */"  # no `*`, no space
    assert data.query_tag("", "dev") == "/* lakeboard:other dev */"
    assert data.query_tag("a/b", "*/") == "/* lakeboard:a/b / */"
    sql = "SELECT :a AS v"
    assert data.tagged(sql, "city-trips/daily", "test").split("\n", 1) == ["/* lakeboard:city-trips/daily test */", sql]


def test_run_sql_sends_the_tagged_statement_with_parameters_unchanged(monkeypatch):
    from databricks.sdk.service.sql import StatementParameterListItem, StatementState

    sent = {}
    reply = SimpleNamespace(
        statement_id="s1", status=SimpleNamespace(state=StatementState.SUCCEEDED, error=None),
        manifest=SimpleNamespace(schema=SimpleNamespace(columns=[SimpleNamespace(name="v")]), truncated=False),
        result=SimpleNamespace(data_array=[["2016-01-01"]], next_chunk_index=None),
    )
    client = SimpleNamespace(statement_execution=SimpleNamespace(execute_statement=lambda **kw: sent.update(kw) or reply))
    monkeypatch.setattr(data, "WAREHOUSE_ID", "wh")
    monkeypatch.setattr(data, "_tag_env", "prod")
    params = [StatementParameterListItem(name="date_from", type="DATE", value="2016-01-01")]
    assert data.run_sql(client, "SELECT :date_from AS v", params, dataset="city-trips/daily")["rows"] == [["2016-01-01"]]
    assert sent["statement"] == "/* lakeboard:city-trips/daily prod */\nSELECT :date_from AS v"
    assert sent["parameters"] == params
    data.run_sql(client, "SELECT * FROM (\nSELECT 1\n) AS lakeboard_access LIMIT 0", [], tag="access:city-trips/daily")
    assert sent["statement"].startswith("/* lakeboard:access:city-trips/daily prod */\nSELECT * FROM (")


def test_every_dataset_still_attributes_when_tagged():
    boards = load_all(env="prod")
    targets = targets_for(boards)
    for d in boards.values():
        for ds in d.datasets.values():
            label = f"{d.slug}/{ds.id}"
            assert attribute(data.tagged(ds.sql, label, "prod"), targets) == Match(label, "tag")
            assert attribute(ds.sql, targets).label == label  # untagged history (before decision 0023)


# --- attribution ----------------------------------------------------------------------------------------------------

def test_tagged_statements():
    assert attribute("/* lakeboard:city-trips/daily prod */\nSELECT 1", TARGETS) == Match("city-trips/daily", "tag")
    assert attribute("/* lakeboard:check:city-trips/daily dev */\nSELECT * FROM (x) LIMIT 0", TARGETS) == \
        Match("city-trips/daily", "tag", "check")
    assert attribute("/* lakeboard:compare:city-trips/daily dev */\nSELECT 1", TARGETS).kind == "check"
    assert attribute("/* lakeboard:access:city-trips/daily prod */\nSELECT 1", TARGETS) == \
        Match("city-trips/daily", "tag", "probe")
    assert attribute("/* lakeboard:usage prod */\nINSERT INTO x VALUES (1)", TARGETS) == Match("usage", "tag", "other")
    assert attribute("/* lakeboard:grants prod */\nGRANT SELECT ON TABLE a.b.c TO `x`", TARGETS).kind == "other"
    assert attribute("/* lakeboard:no-such-board/x prod */\nSELECT 1", TARGETS).kind == "other"  # e.g. a manual test
    assert attribute("/* portal:city-trips/daily prod */\nSELECT 1", TARGETS).label is None  # another project's tag


def test_exact_text_ignores_whitespace():
    assert attribute("  " + DAILY.replace("\n", "\r\n    "), TARGETS) == Match("city-trips/daily", "exact")


def test_older_version_matches_the_most_similar_dataset():
    older = DAILY.replace("count(*) AS trips", "count(*) AS trips, sum(fare_amount) AS fares")
    assert attribute(older, TARGETS) == Match("city-trips/daily", "similar")
    older_comment = DAILY.replace("-- One row per day.", "-- One row per calendar day, weekends included.")
    assert attribute(older_comment, TARGETS) == Match("city-trips/daily", "similar")
    # siblings that share their comment lines are told apart by the rest of the text
    older_p = TARGETS["city-trips/pickups"].replace("count(*) AS trips", "count(DISTINCT vendor_id) AS trips")
    assert attribute(older_p, TARGETS).label == "city-trips/pickups"


def test_check_runs_access_checks_usage_and_other_tools():
    assert attribute(f"SELECT * FROM ({DAILY}) LIMIT 0", TARGETS) == Match("city-trips/daily", "check", "check")
    access = f"SELECT * FROM (\n{DAILY}\n) AS lakeboard_access LIMIT 0"
    assert attribute(access, TARGETS) == Match("city-trips/daily", "access", "probe")
    assert attribute(access.replace("\n", "\r\n"), TARGETS) == Match("city-trips/daily", "access", "probe")
    assert attribute("INSERT INTO IDENTIFIER(:usage_table) (a) VALUES (:a0)", TARGETS).label == "usage"
    for other in ("SELECT 1", "SELECT run_id FROM ops.jobs.runs WHERE status = 'x'", "",
                  f"SELECT sum(trips) FROM ({DAILY})"):  # someone wrapping a dataset by hand is not LakeBoard
        assert attribute(other, TARGETS).label is None


def test_targets_cover_every_dataset():
    boards = load_all(env="prod")
    targets = targets_for(boards)
    assert isinstance(targets, Targets)
    assert len(targets.norm) == sum(len(d.datasets) for d in boards.values())


# --- statistics and flags -------------------------------------------------------------------------------------------

def run(i=0, **kw) -> Run:
    base = dict(statement_id=f"s{i}", is_app=False, viewer="v", status="FINISHED", total_ms=1_000)
    return Run(**{**base, **kw})


def rules(runs, th=None):
    return {f.rule: f for f in flags(runs, th)}


def test_percentiles_and_pruning():
    assert pct([], 50) == 0
    assert pct([5, 1, 3], 50) == 3
    assert pct(range(1, 101), 95) == 95
    assert pruning_pct(0, 0) is None
    assert pruning_pct(25, 75) == 75


def test_quiet_dataset_trips_nothing():
    assert flags([run(i, read_bytes=10 * MIB, read_files=4, read_rows=1_000, produced_rows=100) for i in range(5)]) == []


def test_poor_pruning_needs_a_big_scan_and_few_files_skipped():
    big = [run(i, read_bytes=2 * GIB, read_files=100, pruned_files=10) for i in range(3)]
    f = rules(big)["poor-pruning"]
    assert "9% of files pruned" in f.detail and len(f.examples) == 3
    assert "poor-pruning" not in rules([run(i, read_bytes=2 * GIB, read_files=10, pruned_files=90) for i in range(3)])
    assert "poor-pruning" not in rules([run(i, read_bytes=100 * MIB, read_files=100) for i in range(3)])


def test_spill_queue_compile_and_slow_rules_list_the_worst_runs_first():
    runs = [run(i, total_ms=1_000 * (i + 1), queue_ms=0) for i in range(19)]
    runs.append(run(99, total_ms=200_000, queue_ms=60_000, compile_ms=20_000, spill_bytes=3 * GIB))
    runs.append(run(98, total_ms=100_000, queue_ms=30_000, compile_ms=9_000, spill_bytes=2 * GIB))
    r = rules(runs)
    assert r["spill"].examples == ["s99", "s98"]
    assert r["queueing"].examples[:2] == ["s99", "s98"]
    assert r["compile"].examples[:2] == ["s99", "s98"]
    assert r["slow-p95"].examples[:2] == ["s99", "s98"]


def test_large_scan_few_rows_out():
    r = rules([run(i, read_rows=200_000_000, produced_rows=50) for i in range(3)])
    assert "scan-few-rows" in r
    assert "scan-few-rows" not in rules([run(i, read_rows=200_000_000, produced_rows=5_000_000) for i in range(3)])


def test_cache_hits_and_failures_are_not_measured():
    slow_cached = [run(i, total_ms=500_000, cached=True) for i in range(5)]
    failed = [run(9, total_ms=500_000, status="FAILED")]
    assert flags(slow_cached + failed) == []
    assert "slow-p95" in rules([run(0, total_ms=40_000)])
    assert "slow-p95" not in rules([run(0, total_ms=40_000)], Thresholds(slow_p95_ms=60_000))


def test_report_counts_people_and_never_names_them():
    access = f"SELECT * FROM (\n{DAILY}\n) AS lakeboard_access LIMIT 0"
    texts = {"h1": DAILY, "h2": "SELECT run_id FROM other_tool", "h3": f"SELECT * FROM ({DAILY}) LIMIT 0", "h4": access}
    runs = [("h1", run(1, viewer="hash-a"), "2026-11-20T01:00:00"), ("h1", run(2, viewer="hash-b"), "2026-11-21T01:00:00"),
            ("h1", run(3, viewer="hash-a", is_app=True), "2026-11-21T02:00:00"),
            ("h2", run(4, viewer="hash-c"), "2026-11-22T01:00:00"), ("h3", run(5), "2026-11-22T02:00:00"),
            ("h4", run(6, viewer="hash-b"), "2026-11-22T03:00:00")]
    md = render("prod", "wh", 14, texts, runs, Targets(TARGETS), log_ids={"s1": "city-trips/daily", "zz": "x/y"})
    assert "| Dataset runs attributed | 3 |" in md
    assert "| `check.py` and `compare_snapshot.py` runs, not counted below | 1 |" in md
    assert "| Shared-data access checks (`LIMIT 0`), counted apart | 1 |" in md
    assert "| Not attributed (other tools on the same client, ambiguous or unknown SQL) | 1 |" in md
    assert "2 logged dataset statements, 1 found in history, 1 attributed to the same dataset" in md
    assert "| `city-trips/daily` | 2 / 1 | 2 | 0 | 0 | 1 |" in md  # viewer / app runs, viewers, cache, failed, access
    assert "hash-a" not in md and "@" not in md


def test_report_with_flags_lists_rules_and_examples():
    texts = {"h1": DAILY}
    runs = [("h1", run(i, total_ms=60_000, spill_bytes=2 * GIB), "2026-11-20T01:00:00") for i in range(3)]
    md = render("dev", "wh", 7, texts, runs, TARGETS)
    assert "## Flagged datasets" in md and "| `city-trips/daily` | spill |" in md and "`s0`" in md
    assert "- **slow-p95**:" in md
