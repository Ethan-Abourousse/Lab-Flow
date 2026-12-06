"""Build a shareable, standalone HTML comparison of two scenarios."""

from __future__ import annotations

from html import escape
from pathlib import Path
from textwrap import fill

import pandas as pd
import plotly.graph_objects as go
import plotly.io as pio
from matplotlib.backends.backend_pdf import PdfPages
from matplotlib.figure import Figure
from scipy import stats

from src.models import SimulationConfiguration


METRICS = {
    "mean_turnaround_minutes": ("Mean turnaround time", "min", "lower"),
    "p95_turnaround_minutes": ("P95 turnaround time", "min", "lower"),
    "mean_urgent_turnaround_minutes": ("Urgent turnaround time", "min", "lower"),
    "deadline_compliance_rate": ("Deadline compliance", "%", "higher"),
    "throughput_per_hour": ("Throughput", "samples/hour", "higher"),
    "work_in_progress": ("Work in progress", "samples", "lower"),
}

GLOSSARY = {
    "Turnaround time (TAT)": "Time from sample arrival to report transmission, including waiting and processing.",
    "P95 turnaround time": "The time at or below which 95% of completed samples finish, calculated in each replication.",
    "Urgent turnaround time": "The average turnaround time for samples marked urgent.",
    "Deadline compliance": "The percentage of completed samples that finish within their assigned turnaround target.",
    "Resource utilization": "The share of available resource time spent processing, measured over the full observation window.",
    "Mean waiting time": "The average time a sample spends waiting before a stage begins.",
    "Replication": "One simulation run with a reproducible random seed; repeated runs show variability.",
    "95% confidence interval": "A statistical uncertainty interval for the mean difference across paired simulation runs, not a guarantee of real-world performance.",
}


def _configuration_settings(config: SimulationConfiguration) -> dict[str, str]:
    """Describe configured inputs without assuming a specific scenario."""
    settings = {
        "Random seed": str(config.random_seed),
        "Configured replications": str(config.replications),
        "Arrival rate": f"{config.arrival_rate_per_hour:g} samples/hour",
        "Arrival window": f"{config.arrival_window_minutes:g} minutes",
        "Simulation time limit": f"{config.max_simulation_minutes:g} minutes",
        "Urgent samples": f"{config.urgent_probability * 100:g}%",
        "Queue scheduling": {
            "fifo": "First in, first out (FIFO)",
            "priority": "Urgent samples first in waiting queues (no interruption of work already underway)",
            "edf": "Earliest absolute deadline first",
        }[config.scheduling_strategy],
        "Centrifugation batching": {
            "fixed_interval": f"Fixed dispatch every {config.centrifugation_fixed_interval_minutes:g} minutes",
            "adaptive": (
                "Dispatch when a batch is full, an urgent sample is waiting, "
                f"or the oldest sample has waited {config.centrifugation_batch_wait_threshold_minutes:g} minutes"
            ),
        }[config.centrifugation_strategy],
        "Department mix": ", ".join(
            f"{department.value.title()} {fraction * 100:g}%"
            for department, fraction in config.department_mix.items()
        ),
        "Centrifugation required": ", ".join(
            department.value.title()
            for department, required in config.centrifugation_required.items()
            if required
        ) or "None",
        "Turnaround targets": ", ".join(
            f"{priority.value.title()} {minutes:g} min"
            for priority, minutes in config.target_turnaround_minutes.items()
        ),
    }
    for name, resource in config.resources.items():
        label = name.replace("_", " ").capitalize()
        settings[f"{label} capacity"] = str(resource.capacity)
        settings[f"{label} processing time"] = (
            f"{resource.min_processing_minutes:g}-{resource.max_processing_minutes:g} min"
            + (" per batch" if name == "centrifugation" else " per sample")
        )
        if resource.batch_capacity is not None:
            settings[f"{label} batch capacity"] = f"{resource.batch_capacity} samples"
    settings["Equipment failure"] = (
        "; ".join(
            f"{name.replace('_', ' ')}: {failure['capacity_reduction']} unit(s) "
            f"unavailable after minute {failure['start_minutes']} for "
            f"{failure['duration_minutes']} minutes, after ongoing work finishes"
            for name, failure in config.resource_failures.items()
        )
        or "None configured"
    )
    return settings


def _configuration_changes(
    baseline: SimulationConfiguration, candidate: SimulationConfiguration
) -> list[tuple[str, str, str]]:
    """Return differences in the displayed inputs for the selected pair."""
    before = _configuration_settings(baseline)
    after = _configuration_settings(candidate)
    return [
        (key, before.get(key, "Not configured"), after.get(key, "Not configured"))
        for key in dict.fromkeys((*before, *after))
        if before.get(key) != after.get(key)
    ]


def _paired_summary(
    baseline: pd.DataFrame, candidate: pd.DataFrame, metric: str
) -> dict[str, float | int]:
    """Summarize candidate-minus-baseline differences for matching replications."""
    paired = baseline[["replication_id", metric]].merge(
        candidate[["replication_id", metric]],
        on="replication_id",
        suffixes=("_baseline", "_candidate"),
        validate="one_to_one",
    )
    paired = paired.dropna(subset=[f"{metric}_baseline", f"{metric}_candidate"])
    differences = (
        paired[f"{metric}_candidate"] - paired[f"{metric}_baseline"]
    )
    if differences.empty:
        raise ValueError(f"No paired finite observations available for {metric}.")

    mean_delta = float(differences.mean())
    if len(differences) > 1:
        margin = float(
            stats.sem(differences)
            * stats.t.ppf(0.975, df=len(differences) - 1)
        )
    else:
        margin = 0.0
    return {
        "baseline_mean": float(paired[f"{metric}_baseline"].mean()),
        "candidate_mean": float(paired[f"{metric}_candidate"].mean()),
        "delta": mean_delta,
        "ci_low": mean_delta - margin,
        "ci_high": mean_delta + margin,
        "n": int(len(differences)),
    }


def _format_metric(value: float, metric: str) -> str:
    if metric == "deadline_compliance_rate":
        return f"{value * 100:.1f}%"
    if metric == "throughput_per_hour":
        return f"{value:.2f} samples/h"
    if metric == "work_in_progress":
        return f"{value:.2f} samples"
    return f"{value:.1f} min"


def _benefit_delta(delta: float, direction: str) -> float:
    """Convert candidate-minus-baseline to positive-is-better orientation."""
    return -delta if direction == "lower" else delta


def _improvement_text(
    metric: str,
    summary: dict[str, float | int],
) -> str:
    label, _, direction = METRICS[metric]
    baseline_value = float(summary["baseline_mean"])
    candidate_value = float(summary["candidate_mean"])
    delta = float(summary["delta"])
    benefit = _benefit_delta(delta, direction)
    if metric == "deadline_compliance_rate":
        amount = f"{abs(delta) * 100:.1f} percentage points"
    elif metric == "throughput_per_hour":
        amount = f"{abs(delta):.2f} samples/hour"
    elif metric == "work_in_progress":
        amount = f"{abs(delta):.2f} samples"
    else:
        amount = f"{abs(delta):.1f} minutes"
    change = "improved" if benefit > 0 else "worsened" if benefit < 0 else "was unchanged"
    return (
        f"<li><strong>{label}:</strong> {change}, from "
        f"{_format_metric(baseline_value, metric)} to "
        f"{_format_metric(candidate_value, metric)}"
        + (f" ({amount})." if benefit != 0 else ".")
        + "</li>"
    )


def _resource_summary(
    baseline: pd.DataFrame, candidate: pd.DataFrame
) -> pd.DataFrame:
    required = {"resource_name", "utilization", "mean_waiting_minutes"}
    for label, frame in (("baseline", baseline), ("candidate", candidate)):
        missing = required - set(frame.columns)
        if missing:
            raise ValueError(f"{label} resource data is missing columns: {sorted(missing)}")
    baseline_means = (
        baseline.groupby("resource_name")[["utilization", "mean_waiting_minutes"]]
        .mean()
        .reset_index()
    )
    candidate_means = (
        candidate.groupby("resource_name")[["utilization", "mean_waiting_minutes"]]
        .mean()
        .reset_index()
    )
    merged = baseline_means.merge(
        candidate_means,
        on="resource_name",
        how="outer",
        suffixes=("_baseline", "_candidate"),
        validate="one_to_one",
    )
    if merged.drop(columns="resource_name").isna().any().any():
        raise ValueError(
            "The scenarios do not export matching resource statistics; "
            "rerun `python main.py all` before generating the report."
        )
    return merged.sort_values("resource_name")


def _metric_chart(
    summaries: dict[str, dict[str, float | int]],
    baseline_name: str,
    candidate_name: str,
) -> go.Figure:
    metrics = [
        "mean_turnaround_minutes",
        "p95_turnaround_minutes",
        "mean_urgent_turnaround_minutes",
    ]
    labels = [METRICS[metric][0] for metric in metrics]
    fig = go.Figure()
    fig.add_bar(
        name=baseline_name,
        x=labels,
        y=[summaries[m]["baseline_mean"] for m in metrics],
        marker_color="#94a3b8",
    )
    fig.add_bar(
        name=candidate_name,
        x=labels,
        y=[summaries[m]["candidate_mean"] for m in metrics],
        marker_color="#0f766e",
    )
    fig.update_layout(
        barmode="group",
        title="Turnaround time comparison",
        yaxis_title="Minutes",
        legend_title="Scenario",
        margin=dict(t=60, l=20, r=20, b=20),
    )
    return fig


def _paired_effect_chart(summaries: dict[str, dict[str, float | int]]) -> go.Figure:
    metrics = [
        "mean_turnaround_minutes",
        "p95_turnaround_minutes",
        "mean_urgent_turnaround_minutes",
        "deadline_compliance_rate",
    ]
    labels = [METRICS[metric][0] for metric in metrics]
    benefits = [
        _benefit_delta(float(summaries[m]["delta"]), METRICS[m][2])
        * (100 if m == "deadline_compliance_rate" else 1)
        for m in metrics
    ]
    ci_lows = [
        _benefit_delta(
            float(summaries[m]["ci_high" if METRICS[m][2] == "lower" else "ci_low"]),
            METRICS[m][2],
        )
        * (100 if m == "deadline_compliance_rate" else 1)
        for m in metrics
    ]
    ci_highs = [
        _benefit_delta(
            float(summaries[m]["ci_low" if METRICS[m][2] == "lower" else "ci_high"]),
            METRICS[m][2],
        )
        * (100 if m == "deadline_compliance_rate" else 1)
        for m in metrics
    ]
    errors_plus = [max(0.0, high - value) for high, value in zip(ci_highs, benefits)]
    errors_minus = [max(0.0, value - low) for low, value in zip(ci_lows, benefits)]
    fig = go.Figure(
        go.Scatter(
            x=benefits,
            y=labels,
            mode="markers",
            marker=dict(size=11, color="#0f766e"),
            error_x=dict(
                type="data",
                symmetric=False,
                array=errors_plus,
                arrayminus=errors_minus,
                color="#475569",
                thickness=1.5,
                width=5,
            ),
            hovertemplate="%{y}: %{x:.2f}<extra></extra>",
        )
    )
    fig.add_vline(x=0, line_dash="dash", line_color="#94a3b8")
    fig.update_layout(
        title="Paired change (positive = improvement; 95% CI)",
        xaxis_title="Improvement vs. baseline (minutes or percentage points)",
        yaxis_title="",
        margin=dict(t=60, l=20, r=20, b=20),
    )
    return fig


def _resource_chart(resources: pd.DataFrame, metric: str, title: str, y_title: str) -> go.Figure:
    fig = go.Figure()
    fig.add_bar(
        name="Baseline",
        x=resources["resource_name"],
        y=resources[f"{metric}_baseline"],
        marker_color="#94a3b8",
    )
    fig.add_bar(
        name="Candidate",
        x=resources["resource_name"],
        y=resources[f"{metric}_candidate"],
        marker_color="#0f766e",
    )
    fig.update_layout(
        barmode="group",
        title=title,
        yaxis_title=y_title,
        xaxis_title="Resource",
        margin=dict(t=60, l=20, r=20, b=20),
    )
    if metric == "utilization":
        fig.update_yaxes(tickformat=".0%")
    return fig


def _write_pdf_report(
    path: Path,
    baseline_name: str,
    candidate_name: str,
    baseline_description: str,
    candidate_description: str,
    summaries: dict[str, dict[str, float | int]],
    resources: pd.DataFrame,
    baseline_config: SimulationConfiguration,
    candidate_config: SimulationConfiguration,
) -> None:
    """Write a printable, static version of the comparison."""
    colors = ("#94a3b8", "#0f766e")
    metrics = (
        "mean_turnaround_minutes",
        "p95_turnaround_minutes",
        "mean_urgent_turnaround_minutes",
    )
    labels = ("Mean TAT", "P95 TAT", "Urgent TAT")
    pairs = min(int(summary["n"]) for summary in summaries.values())

    with PdfPages(path) as pdf:
        fig = Figure(figsize=(8.27, 11.69), facecolor="white", layout="constrained")
        grid = fig.add_gridspec(4, 1, height_ratios=(1.15, 2.8, 1.7, 0.8))
        intro = fig.add_subplot(grid[0])
        intro.axis("off")
        intro.text(0, 0.95, "LABFLOW  /  SCENARIO COMPARISON",
                   fontsize=12, color=colors[1], fontweight="bold", va="top")
        intro.text(0, 0.62, "What changes when the workflow changes?",
                   fontsize=19, color="#14213d", fontweight="bold", va="top")
        intro.text(0, 0.20, f"{baseline_name}  vs  {candidate_name}",
                   fontsize=10, color="#526079", va="top")

        chart = fig.add_subplot(grid[1])
        positions = list(range(len(metrics)))
        chart.barh([p - 0.18 for p in positions],
                   [summaries[m]["baseline_mean"] for m in metrics],
                   height=0.36, label="Baseline", color=colors[0])
        chart.barh([p + 0.18 for p in positions],
                   [summaries[m]["candidate_mean"] for m in metrics],
                   height=0.36, label="Compared scenario", color=colors[1])
        chart.set_yticks(positions, labels)
        chart.invert_yaxis()
        chart.set_xlabel("Minutes")
        chart.set_title("Turnaround time (lower is better)", loc="left", fontweight="bold")
        chart.legend(frameon=False, loc="lower right")

        summary = fig.add_subplot(grid[2])
        summary.axis("off")
        summary.text(0, 1, "Results at a glance", fontsize=14,
                     color="#14213d", fontweight="bold", va="top")
        lines = []
        for metric in (*metrics, "deadline_compliance_rate"):
            result = summaries[metric]
            lines.append(
                f"{METRICS[metric][0]}: "
                f"{_format_metric(float(result['baseline_mean']), metric)}  "
                f"to  {_format_metric(float(result['candidate_mean']), metric)}"
            )
        summary.text(0, 0.82, "\n".join(lines), fontsize=11, linespacing=1.8, va="top")
        summary.text(0, 0.04, f"Based on up to {pairs} matched replication pairs.",
                     fontsize=9, color="#526079")

        disclaimer = fig.add_subplot(grid[3])
        disclaimer.axis("off")
        disclaimer.text(
            0, 0.9,
            fill("Synthetic data and illustrative assumptions only. This simulation does not "
                 "represent a real laboratory or provide medical advice.", 93),
            fontsize=9, color="#526079", va="top",
        )
        pdf.savefig(fig)

        fig = Figure(figsize=(8.27, 11.69), facecolor="white", layout="constrained")
        grid = fig.add_gridspec(4, 1, height_ratios=(1.1, 2.2, 2.2, 1.1))
        intro = fig.add_subplot(grid[0])
        intro.axis("off")
        intro.text(0, 1, "Scenarios and resource impact", fontsize=18,
                   color="#14213d", fontweight="bold", va="top")
        intro.text(0, 0.72, fill(f"Baseline: {baseline_description}", 98), fontsize=9, va="top")
        intro.text(0, 0.35, fill(f"Compared: {candidate_description}", 98), fontsize=9, va="top")

        positions = list(range(len(resources)))
        for index, (metric, title, xlabel) in enumerate((
            ("mean_waiting_minutes", "Mean waiting time by resource", "Minutes"),
            ("utilization", "Resource utilization", "Fraction of observation window"),
        ), start=1):
            chart = fig.add_subplot(grid[index])
            chart.barh([p - 0.18 for p in positions], resources[f"{metric}_baseline"],
                       height=0.36, color=colors[0], label="Baseline")
            chart.barh([p + 0.18 for p in positions], resources[f"{metric}_candidate"],
                       height=0.36, color=colors[1], label="Compared scenario")
            chart.set_yticks(positions, [name.replace("_", " ") for name in resources["resource_name"]],
                             fontsize=8)
            chart.invert_yaxis()
            chart.set_title(title, loc="left", fontweight="bold")
            chart.set_xlabel(xlabel)
            chart.legend(frameon=False, fontsize=8, loc="lower right")

        note = fig.add_subplot(grid[3])
        note.axis("off")
        note.text(
            0, 0.95,
            fill("Decision-support experiment, not evidence of real-world operational impact. "
                 "Processing times, capacities, and arrivals are assumptions. Resource "
                 "utilization is normalized over the configured observation window.", 93),
            fontsize=9, color="#526079", va="top",
        )
        pdf.savefig(fig)

        sections = [
            (
                "How the simulation works",
                [
                    "LabFlow is a discrete-event simulation: it follows synthetic samples through "
                    "registration, preparation, optional centrifugation, department-specific analysis, "
                    "validation, and report transmission. Samples may wait when resources are busy.",
                    "The reference scenario uses the settings listed below. Differences in the shown "
                    "settings appear under 'What changed'. Capacity means the number "
                    "of parallel units, not the number of samples in a centrifuge batch.",
                    "Configuration values shown are the current settings; rerun both scenarios after "
                    "changing them. Reported outcomes use completed samples in the exported runs.",
                ],
            ),
            (
                "How to read the results",
                [f"{term}: {definition}" for term, definition in GLOSSARY.items()],
            ),
            (
                f"Reference settings: {baseline_name}",
                [f"{label}: {value}" for label, value in _configuration_settings(baseline_config).items()],
            ),
            (
                f"What changed: {candidate_name} compared with {baseline_name}",
                [
                    f"{label}: {before} -> {after}"
                    for label, before, after in _configuration_changes(
                        baseline_config, candidate_config
                    )
                ] or ["No differences among the settings shown."],
            ),
        ]
        lines: list[tuple[str, bool]] = []
        for heading, paragraphs in sections:
            lines.append((heading, True))
            for paragraph in paragraphs:
                lines.extend((line, False) for line in fill(paragraph, 105).splitlines())
                lines.append(("", False))
        page_size = 43
        for start in range(0, len(lines), page_size):
            page = Figure(figsize=(8.27, 11.69), facecolor="white")
            page.text(0.08, 0.96, "LABFLOW  /  READER'S GUIDE",
                      fontsize=11, color=colors[1], fontweight="bold", va="top")
            y = 0.92
            for line, heading in lines[start:start + page_size]:
                page.text(0.08, y, line, fontsize=10 if heading else 9,
                          color="#14213d" if heading else "#34445a",
                          fontweight="bold" if heading else "normal", va="top")
                y -= 0.020
            pdf.savefig(page)


def generate_scenario_comparison_report(
    baseline_name: str,
    candidate_name: str,
    baseline_description: str,
    candidate_description: str,
    baseline_kpis: pd.DataFrame,
    candidate_kpis: pd.DataFrame,
    baseline_resources: pd.DataFrame,
    candidate_resources: pd.DataFrame,
    output_path: str | Path,
    baseline_config: SimulationConfiguration,
    candidate_config: SimulationConfiguration,
) -> Path:
    """Generate a self-contained HTML report from exported replication tables."""
    if baseline_name == candidate_name:
        raise ValueError("Choose two different scenarios to compare.")
    if baseline_kpis.empty or candidate_kpis.empty:
        raise ValueError("Both scenarios need non-empty KPI replication tables.")
    required_kpis = {"replication_id", *METRICS}
    for label, frame in ((baseline_name, baseline_kpis), (candidate_name, candidate_kpis)):
        missing = required_kpis - set(frame.columns)
        if missing:
            raise ValueError(f"{label} KPI data is missing columns: {sorted(missing)}")
        if frame["replication_id"].duplicated().any():
            raise ValueError(f"{label} KPI data contains duplicate replication IDs.")
    if baseline_resources.empty or candidate_resources.empty:
        raise ValueError("Both scenarios need non-empty resource statistics.")

    baseline_ids = set(baseline_kpis["replication_id"])
    candidate_ids = set(candidate_kpis["replication_id"])
    if not baseline_ids.intersection(candidate_ids):
        raise ValueError("The scenarios have no matching replication IDs to compare.")

    summaries = {
        metric: _paired_summary(baseline_kpis, candidate_kpis, metric)
        for metric in METRICS
    }
    resources = _resource_summary(baseline_resources, candidate_resources)

    summary_items = "".join(
        _improvement_text(metric, summaries[metric])
        for metric in (
            "mean_turnaround_minutes",
            "p95_turnaround_minutes",
            "mean_urgent_turnaround_minutes",
            "deadline_compliance_rate",
        )
    )
    strongest_wait_change = resources.assign(
        wait_reduction=resources["mean_waiting_minutes_baseline"]
        - resources["mean_waiting_minutes_candidate"]
    ).sort_values("wait_reduction", ascending=False).iloc[0]
    wait_change = float(strongest_wait_change["wait_reduction"])
    bottleneck_text = (
        f"The largest resource-level waiting-time reduction is at "
        f"<strong>{strongest_wait_change['resource_name']}</strong>: "
        f"{abs(wait_change):.1f} minutes."
        if wait_change > 0
        else f"No resource shows a lower mean wait in the candidate; the largest change is "
        f"at <strong>{strongest_wait_change['resource_name']}</strong>."
    )

    paired_count = min(
        int(summaries[metric]["n"]) for metric in summaries
    )
    metric_rows = []
    for metric, (label, _, direction) in METRICS.items():
        summary = summaries[metric]
        base = float(summary["baseline_mean"])
        cand = float(summary["candidate_mean"])
        delta = float(summary["delta"])
        benefit = _benefit_delta(delta, direction)
        if metric == "deadline_compliance_rate":
            delta_text = f"{delta * 100:+.2f} pp"
        elif metric == "throughput_per_hour":
            delta_text = f"{delta:+.2f} samples/h"
        elif metric == "work_in_progress":
            delta_text = f"{delta:+.2f} samples"
        else:
            delta_text = f"{delta:+.1f} min"
        effect = "Improvement" if benefit > 0 else "Worsening" if benefit < 0 else "No change"
        metric_rows.append(
            "<tr>"
            f"<th scope='row'>{label}</th>"
            f"<td>{_format_metric(base, metric)}</td>"
            f"<td>{_format_metric(cand, metric)}</td>"
            f"<td>{delta_text}</td>"
            f"<td>{effect}</td>"
            "</tr>"
        )

    resource_rows = []
    for _, row in resources.iterrows():
        resource_rows.append(
            "<tr>"
            f"<th scope='row'>{row['resource_name']}</th>"
            f"<td>{row['utilization_baseline'] * 100:.1f}%</td>"
            f"<td>{row['utilization_candidate'] * 100:.1f}%</td>"
            f"<td>{row['mean_waiting_minutes_baseline']:.1f}</td>"
            f"<td>{row['mean_waiting_minutes_candidate']:.1f}</td>"
            "</tr>"
        )

    charts = [
        _metric_chart(summaries, baseline_name, candidate_name),
        _paired_effect_chart(summaries),
        _resource_chart(resources, "utilization", "Resource utilization", "Utilization"),
        _resource_chart(
            resources,
            "mean_waiting_minutes",
            "Mean waiting time by resource",
            "Minutes",
        ),
    ]
    chart_blocks = [
        pio.to_html(
            chart,
            full_html=False,
            include_plotlyjs=True if index == 0 else False,
            config={"responsive": True, "displaylogo": False},
        )
        for index, chart in enumerate(charts)
    ]

    settings_rows = "".join(
        f"<tr><th scope='row'>{escape(label)}</th><td>{escape(value)}</td></tr>"
        for label, value in _configuration_settings(baseline_config).items()
    )
    changes = _configuration_changes(baseline_config, candidate_config)
    change_rows = "".join(
        f"<tr><th scope='row'>{escape(label)}</th>"
        f"<td>{escape(before)}</td><td>{escape(after)}</td></tr>"
        for label, before, after in changes
    ) or "<tr><td colspan='3'>No differences among the settings shown.</td></tr>"
    glossary_items = "".join(
        f"<dt><strong>{escape(term)}</strong></dt><dd>{escape(definition)}</dd>"
        for term, definition in GLOSSARY.items()
    )

    output = Path(output_path)
    if output.suffix.lower() != ".html":
        raise ValueError("The report output path must end in .html.")
    output.parent.mkdir(parents=True, exist_ok=True)
    _write_pdf_report(
        output.with_suffix(".pdf"),
        baseline_name,
        candidate_name,
        baseline_description,
        candidate_description,
        summaries,
        resources,
        baseline_config,
        candidate_config,
    )
    baseline_name = escape(baseline_name)
    candidate_name = escape(candidate_name)
    baseline_description = escape(baseline_description)
    candidate_description = escape(candidate_description)
    pdf_filename = escape(Path(output_path).with_suffix(".pdf").name, quote=True)
    html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="description" content="Synthetic laboratory workflow scenario comparison: {baseline_name} vs {candidate_name}.">
  <title>LabFlow | Scenario comparison</title>
  <style>
    :root {{ color-scheme: light; --ink:#14213d; --muted:#526079; --teal:#0f766e; --pale:#eaf5f3; --line:#dce4ec; }}
    * {{ box-sizing:border-box; }}
    body {{ margin:0; background:#f5f7fa; color:var(--ink); font:16px/1.6 Inter,ui-sans-serif,system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; }}
    main {{ max-width:1100px; margin:auto; padding:32px 22px 72px; }}
    .hero {{ background:#14213d; color:#fff; border-radius:20px; padding:36px clamp(22px,5vw,58px); }}
    .eyebrow {{ color:#9ce3d8; letter-spacing:.12em; font-size:.78rem; font-weight:700; text-transform:uppercase; }}
    h1 {{ font-size:clamp(2rem,5vw,3.5rem); line-height:1.08; letter-spacing:-.04em; margin:.6rem 0 1rem; }}
    h2 {{ margin:0 0 14px; letter-spacing:-.02em; }}
    h3 {{ margin:.2rem 0; }}
    .hero p {{ color:#d5deeb; max-width:780px; }}
    .download {{ display:inline-block; margin-top:20px; padding:10px 18px; border-radius:8px; background:#fff; color:#14213d; font-weight:700; text-decoration:none; }}
    .download:hover {{ background:#eaf5f3; }}
    .pill {{ display:inline-block; background:#ffffff1a; border:1px solid #ffffff3d; border-radius:999px; padding:4px 11px; font-size:.82rem; margin:4px 4px 0 0; }}
    section,.panel {{ background:#fff; border:1px solid var(--line); border-radius:16px; padding:24px; margin-top:22px; }}
    .synthetic {{ background:#fff9e8; border-color:#eedb9d; }}
    .scenarios {{ display:grid; grid-template-columns:1fr 1fr; gap:16px; }}
    .scenario {{ background:#f7f9fc; padding:18px; border-radius:12px; }}
    .scenario.candidate {{ background:var(--pale); }}
    .label {{ font-size:.78rem; color:var(--muted); font-weight:700; letter-spacing:.08em; text-transform:uppercase; }}
    p {{ margin:.45rem 0; }}
    ul {{ padding-left:1.2rem; }}
    li {{ margin:.5rem 0; }}
    table {{ border-collapse:collapse; width:100%; margin-top:12px; font-variant-numeric:tabular-nums; }}
    th,td {{ text-align:left; border-bottom:1px solid var(--line); padding:11px 9px; }}
    thead th {{ color:var(--muted); font-size:.82rem; }}
    .chart {{ margin-top:18px; min-height:340px; }}
    .fine {{ font-size:.88rem; color:var(--muted); }}
    .callout {{ background:var(--pale); border-left:4px solid var(--teal); padding:14px 18px; border-radius:8px; }}
    footer {{ color:var(--muted); font-size:.85rem; text-align:center; padding:28px 8px; }}
    a {{ color:var(--teal); }}
    @media (max-width:680px) {{ main {{ padding:14px 12px 40px; }} .scenarios {{ grid-template-columns:1fr; }} section,.panel {{ padding:16px; overflow-x:auto; }} table {{ min-width:640px; }} }}
    @media print {{ body {{ background:#fff; }} main {{ max-width:none; }} .hero {{ print-color-adjust:exact; }} }}
  </style>
</head>
<body>
<main>
  <header class="hero">
    <div class="eyebrow">LabFlow · Discrete-event simulation · DMAIC Improve</div>
    <h1>What changes when the workflow changes?</h1>
    <p>A comparison of two simulated laboratory operating scenarios, using matched
    replication IDs to examine how changes to the workflow affect the results.</p>
    <span class="pill">{baseline_name}</span>
    <span aria-hidden="true">→</span>
    <span class="pill">{candidate_name}</span>
    <div><a class="download" href="{pdf_filename}" download>Download report as PDF</a></div>
  </header>

  <section class="synthetic" aria-label="Synthetic data disclaimer">
    <strong>Illustrative simulation only.</strong> All inputs and results are synthetic,
    configurable assumptions. This is not a representation of a real laboratory,
    patient data, medical advice, or a clinical diagnosis. Resource cost is a relative
    capacity-unit proxy, not a financial estimate.
  </section>

  <section>
    <h2>What is LabFlow simulating?</h2>
    <p>LabFlow is a discrete-event simulation: a computer model that follows synthetic
    samples as they arrive, wait for limited resources, and move through a laboratory.
    It is designed to explore workflow improvements, not to predict results for a real facility.</p>
    <p><strong>Workflow:</strong> arrival → registration → preparation → centrifugation
    if required → department-specific analysis → validation → report transmission.</p>
    <p>A resource's <strong>capacity</strong> is the number of parallel units available.
    Centrifugation can process several samples together in a batch, whose maximum size
    is shown separately below.</p>
  </section>

  <section>
    <h2>Scenarios at a glance</h2>
    <div class="scenarios">
      <article class="scenario">
        <div class="label">Baseline</div><h3>{baseline_name}</h3>
        <p>{baseline_description}</p>
      </article>
      <article class="scenario candidate">
        <div class="label">Compared scenario</div><h3>{candidate_name}</h3>
        <p>{candidate_description}</p>
      </article>
    </div>
    <h3>Reference scenario: configured settings</h3>
    <table><thead><tr><th scope="col">Setting</th><th scope="col">Reference value</th></tr></thead>
      <tbody>{settings_rows}</tbody>
    </table>
    <h3>What changes in the compared scenario?</h3>
    <table><thead><tr><th scope="col">Setting</th><th scope="col">Reference</th><th scope="col">Compared</th></tr></thead>
      <tbody>{change_rows}</tbody>
    </table>
    <p class="fine">These are the current configuration settings, not a saved snapshot of
    the exports. Re-run both scenarios if the configuration has changed since the results
    were generated. Priority scheduling reorders waiting samples; it does not interrupt work
    already in progress.</p>
  </section>

  <section>
    <h2>How to read this report</h2>
    <dl>{glossary_items}</dl>
    <p class="fine">Results are paired by replication ID. Scenarios with the same seed use
    comparable random streams; changes such as a different arrival rate can change the
    arrivals themselves. The exported tables do not independently verify identical inputs.
    Turnaround and deadline metrics describe completed samples; incomplete samples are excluded.</p>
  </section>

  <section>
    <h2>What changed in the results?</h2>
    <div class="callout"><strong>Based on {paired_count} paired replications.</strong>
    Candidate-minus-baseline differences use matching replication IDs; the effect chart
    shows paired 95% confidence intervals. Positive values mean improvement in that chart.</div>
    <ul>{summary_items}</ul>
    <p>{bottleneck_text}</p>
  </section>

  <section>
    <h2>Key performance indicators</h2>
    <div class="chart">{chart_blocks[0]}</div>
    <div class="chart">{chart_blocks[1]}</div>
    <p class="fine">TAT = turnaround time. Paired confidence intervals describe simulation
    uncertainty, not guarantees about real-world performance.</p>
    <table>
      <thead><tr><th scope="col">Metric</th><th scope="col">Baseline</th><th scope="col">Candidate</th><th scope="col">Candidate − baseline</th><th scope="col">Direction</th></tr></thead>
      <tbody>{''.join(metric_rows)}</tbody>
    </table>
  </section>

  <section>
    <h2>Where did the resource pressure move?</h2>
    <div class="chart">{chart_blocks[2]}</div>
    <div class="chart">{chart_blocks[3]}</div>
    <p class="fine">Resource figures are averaged over exported replications and normalized
    to the configured observation window. Lower utilization is not automatically better:
    interpret it alongside waiting time and throughput.</p>
    <table>
      <thead><tr><th scope="col">Resource</th><th scope="col">Baseline utilization</th><th scope="col">Candidate utilization</th><th scope="col">Baseline mean wait (min)</th><th scope="col">Candidate mean wait (min)</th></tr></thead>
      <tbody>{''.join(resource_rows)}</tbody>
    </table>
  </section>

  <section>
    <h2>How to interpret this comparison</h2>
    <p>This is a decision-support experiment, not proof of operational impact. The model
    uses a simplified workflow, assumed processing-time ranges, synthetic arrivals, and
    an illustrative relative-cost proxy. A real implementation would require validated
    local data, stakeholder review, and operational constraints before any recommendation.</p>
    <p>Reproduce or compare another pair with:
    <code>python main.py compare --baseline {baseline_name} --candidate {candidate_name}</code>.</p>
  </section>

  <footer>LabFlow · Synthetic data · Reproducible scenario comparison</footer>
</main>
</body>
</html>"""

    output.write_text(html, encoding="utf-8")
    return output
