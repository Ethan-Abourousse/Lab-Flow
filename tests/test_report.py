"""Tests for the shareable scenario-comparison report."""

import re

import pandas as pd
import pytest

from src.generate_data import load_scenario_configurations
from src.report import (
    _configuration_changes,
    _paired_effect_chart,
    _paired_summary,
    generate_scenario_comparison_report,
)


def _kpis(offset: float) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "replication_id": [0, 1, 2],
            "mean_turnaround_minutes": [40 + offset, 50 + offset, 30 + offset],
            "p95_turnaround_minutes": [90 + offset, 100 + offset, 80 + offset],
            "mean_urgent_turnaround_minutes": [35 + offset, 45 + offset, 25 + offset],
            "deadline_compliance_rate": [0.9 - offset / 100, 0.8 - offset / 100, 1.0 - offset / 100],
            "throughput_per_hour": [5.0 - offset / 100, 4.0 - offset / 100, 6.0 - offset / 100],
            "work_in_progress": [3.0 + offset / 10, 4.0 + offset / 10, 2.0 + offset / 10],
        }
    )


def _resources(wait_offset: float) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "replication_id": [0, 1],
            "resource_name": ["analyzer", "analyzer"],
            "utilization": [0.4, 0.5],
            "mean_waiting_minutes": [20 + wait_offset, 24 + wait_offset],
        }
    )


def test_paired_summary_uses_matching_replication_ids():
    baseline = pd.DataFrame(
        {"replication_id": [0, 1, 2], "mean_turnaround_minutes": [10.0, 20.0, 30.0]}
    )
    candidate = pd.DataFrame(
        {"replication_id": [2, 0, 1], "mean_turnaround_minutes": [25.0, 7.0, 18.0]}
    )

    summary = _paired_summary(baseline, candidate, "mean_turnaround_minutes")

    assert summary["n"] == 3
    assert summary["delta"] == pytest.approx(-10.0 / 3.0)


def test_paired_effect_chart_preserves_confidence_intervals_for_both_directions():
    time_summary = {"delta": -2.0, "ci_low": -5.0, "ci_high": -1.0}
    summaries = {
        "mean_turnaround_minutes": time_summary,
        "p95_turnaround_minutes": time_summary,
        "mean_urgent_turnaround_minutes": time_summary,
        "deadline_compliance_rate": {"delta": 0.1, "ci_low": 0.08, "ci_high": 0.15},
    }

    chart = _paired_effect_chart(summaries)
    error = chart.data[0].error_x

    assert list(chart.data[0].x) == pytest.approx([2, 2, 2, 10])
    assert list(error.array) == pytest.approx([3, 3, 3, 5])
    assert list(error.arrayminus) == pytest.approx([1, 1, 1, 2])


def test_report_is_self_contained_and_explains_paired_scenario_changes(tmp_path):
    output = tmp_path / "compare.html"
    result = generate_scenario_comparison_report(
        baseline_name="S0_baseline",
        candidate_name="S8_combined_optimization",
        baseline_description="FIFO baseline",
        candidate_description="Combined improvements",
        baseline_kpis=_kpis(0),
        candidate_kpis=_kpis(-10),
        baseline_resources=_resources(0),
        candidate_resources=_resources(-10),
        output_path=output,
        baseline_config=load_scenario_configurations()["S0_baseline"],
        candidate_config=load_scenario_configurations()["S8_combined_optimization"],
    )

    html = result.read_text(encoding="utf-8")
    assert result == output
    assert "S0_baseline" in html
    assert "S8_combined_optimization" in html
    assert "Based on 3 paired replications" in html
    assert "Candidate − baseline" in html
    assert "10.0 minutes" in html
    assert "Illustrative simulation only" in html
    assert "What is LabFlow simulating?" in html
    assert "What changes in the compared scenario?" in html
    assert "Immunology analyzer capacity" in html
    assert "P95 turnaround time" in html
    assert "Re-run both scenarios" in html
    assert "plotly.js" in html
    assert not re.search(r"<script[^>]+src=[\"']https?://", html)
    assert html.count("plotly-graph-div") == 4
    assert 'href="compare.pdf" download' in html
    assert output.with_suffix(".pdf").read_bytes().startswith(b"%PDF-")


def test_report_rejects_same_scenario_for_both_sides(tmp_path):
    with pytest.raises(ValueError, match="two different scenarios"):
        generate_scenario_comparison_report(
            baseline_name="same",
            candidate_name="same",
            baseline_description="",
            candidate_description="",
            baseline_kpis=_kpis(0),
            candidate_kpis=_kpis(0),
            baseline_resources=_resources(0),
            candidate_resources=_resources(0),
            output_path=tmp_path / "compare.html",
            baseline_config=load_scenario_configurations()["S0_baseline"],
            candidate_config=load_scenario_configurations()["S0_baseline"],
        )


def test_report_rejects_resource_sets_that_do_not_match(tmp_path):
    candidate_resources = _resources(0).assign(resource_name="different_analyzer")

    with pytest.raises(ValueError, match="matching resource statistics"):
        generate_scenario_comparison_report(
            baseline_name="baseline",
            candidate_name="candidate",
            baseline_description="",
            candidate_description="",
            baseline_kpis=_kpis(0),
            candidate_kpis=_kpis(-1),
            baseline_resources=_resources(0),
            candidate_resources=candidate_resources,
            output_path=tmp_path / "compare.html",
            baseline_config=load_scenario_configurations()["S0_baseline"],
            candidate_config=load_scenario_configurations()["S8_combined_optimization"],
        )


def test_scenario_changes_follow_selected_configurations():
    scenarios = load_scenario_configurations()
    baseline = scenarios["S0_baseline"]
    combined = scenarios["S8_combined_optimization"]
    demand = scenarios["S6_demand_increase_30pct"]

    combined_changes = dict(
        (name, (before, after))
        for name, before, after in _configuration_changes(baseline, combined)
    )
    assert combined_changes["Immunology analyzer capacity"] == ("1", "2")
    assert combined_changes["Registration processing time"] == (
        "1-3 min per sample", "0.5-1.5 min per sample"
    )
    assert "Arrival rate" not in combined_changes
    assert ("Arrival rate", "10 samples/hour", "13 samples/hour") in (
        _configuration_changes(baseline, demand)
    )
