"""Result, manifest and markdown output, plus the outside-repo and marker rules.

Everything written is derived from the result dict, so the JSON and markdown
cannot disagree. Decimal fields are fixed-precision strings. Timestamps appear
only in the validation marker, never in the result or manifest, so rerunning on
the same bars produces byte-identical result and manifest files.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Any

from .fetch import ALLOWED_HOST
from .rules import COSTS_BP, ET, RULE_VERSION, Bar, SymbolRuleResult

MANIFEST_SCHEMA = "orb-replay-manifest/v1"
RESULT_SCHEMA = "orb-replay-result/v1"
MARKER_SCHEMA = "orb-replay-validation-marker/v1"
_FOUR_PLACES = Decimal("0.0001")


def assert_outside_repo(out_dir: Path, repo_root: Path) -> Path:
    """Refuse an output directory inside the repository (resolved, symlinks followed)."""
    resolved = out_dir.expanduser().resolve()
    root = repo_root.resolve()
    if resolved == root or root in resolved.parents:
        raise ValueError("output directory must be outside the repository")
    return resolved


def _dec(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value.quantize(_FOUR_PLACES, rounding=ROUND_HALF_EVEN), "f")


def _exact(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _digest(bars: Sequence[Bar]) -> tuple[int, str]:
    rows = []
    for bar in sorted(bars, key=lambda item: item.start):
        rows.append(
            [
                bar.start.astimezone(ET).isoformat(),
                _exact(bar.open),
                _exact(bar.high),
                _exact(bar.low),
                _exact(bar.close),
                _exact(bar.volume),
            ]
        )
    blob = json.dumps(rows, separators=(",", ":"), ensure_ascii=True)
    return len(rows), hashlib.sha256(blob.encode("ascii")).hexdigest()


def build_manifest(
    *,
    sessions: Sequence[date],
    bars_by_symbol: Mapping[str, Mapping[date, Sequence[Bar]]],
    exploration_sessions: Sequence[date] = (),
) -> dict[str, Any]:
    """Input manifest: fetched bar count and a SHA-256 per symbol-day."""
    symbols: dict[str, Any] = {}
    for symbol in sorted(bars_by_symbol):
        days = []
        total = 0
        for day in sorted(sessions):
            count, sha = _digest(bars_by_symbol[symbol].get(day, ()))
            total += count
            days.append({"session_date": day.isoformat(), "bars": count, "sha256": sha})
        symbols[symbol] = {"fetched_bars": total, "days": days}
    return {
        "schema": MANIFEST_SCHEMA,
        "source": {
            "host": ALLOWED_HOST,
            "endpoint": "/v2/stocks/bars",
            "timeframe": "1Min",
            "feed": "sip",
            "adjustment": "raw",
        },
        "sessions": [day.isoformat() for day in sorted(sessions)],
        "exploration_sessions": [
            day.isoformat() for day in sorted(exploration_sessions)
        ],
        "symbols": symbols,
    }


def _trade_dict(trade: Any) -> dict[str, Any]:
    value = {
        "session_date": trade.session_date.isoformat(),
        "signal_time_et": trade.signal_time,
        "signal_bar_start_et": trade.signal_time,
        "first_received_at": "unavailable",
        "data_latency_ms": "unavailable",
        "entry_time_et": trade.entry_time,
        "entry_price": _exact(trade.entry_price),
        "exit_time_et": trade.exit_time,
        "exit_price": _exact(trade.exit_price),
        "gross_bp": _dec(trade.gross_bp),
    }
    if trade.quote_evidence is not None:
        value["quote_evidence"] = _json_value(trade.quote_evidence)
    return value


def _symbol_dict(result: SymbolRuleResult) -> dict[str, Any]:
    return {
        "symbol": result.symbol,
        "n": result.n,
        "sessions": result.sessions,
        "scored_days": result.scored_days,
        "trade_days": result.trade_days,
        "no_trade_days": result.no_trade_days,
        "incomplete_days": result.incomplete_days,
        "incomplete": [
            {"session_date": day.isoformat(), "reason": reason}
            for day, reason in result.incomplete
        ],
        "trades": [_trade_dict(trade) for trade in result.trades],
        "costs": [
            {
                "cost_bp": stats.cost_bp,
                "total_bp": _dec(stats.total_bp),
                "mean_bp": _dec(stats.mean_bp),
                "win_rate": _dec(stats.win_rate),
                "max_drawdown_bp": _dec(stats.max_drawdown_bp),
            }
            for stats in result.costs
        ],
    }


def _json_value(value: Any) -> Any:
    """Convert capital-metric values without leaking Decimal/date objects."""
    if isinstance(value, Decimal):
        return _dec(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return value


def build_result(
    *,
    period: str,
    start: date,
    end: date,
    sessions: Sequence[date],
    results: Mapping[str, Mapping[int, SymbolRuleResult]],
    exploration_sessions: Sequence[date] = (),
    daily_capital: Mapping[str, Any] | None = None,
    shadow_metadata: Mapping[str, Any] | None = None,
    experiment_metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Per symbol and N results, ordered by symbol then N. No timestamps."""
    rows = []
    for symbol in sorted(results):
        for n in sorted(results[symbol]):
            rows.append(_symbol_dict(results[symbol][n]))
    result = {
        "schema": RESULT_SCHEMA,
        "rule_version": RULE_VERSION,
        "period": {"name": period, "start": start.isoformat(), "end": end.isoformat()},
        "sessions": len(sessions),
        "exploration_sessions": [
            day.isoformat() for day in sorted(exploration_sessions)
        ],
        "costs_bp": list(COSTS_BP),
        "symbols": sorted(results),
        "results": rows,
    }
    if daily_capital is not None:
        result["daily_capital"] = _json_value(daily_capital)
    if shadow_metadata is not None:
        result["shadow"] = _json_value(shadow_metadata)
    if experiment_metadata is not None:
        result["experiment"] = _json_value(experiment_metadata)
    return result


def render_markdown(result: Mapping[str, Any]) -> str:
    """Markdown view of the result dict. Contains only numbers and session dates."""
    period = result["period"]
    lines = [
        "# ORB 1-bar vs 2-bar replay (hk 7197)",
        "",
        f"- rule: `{result['rule_version']}` (fixed; not tuned)",
        f"- period: {period['name']} {period['start']}..{period['end']}",
        f"- XNYS sessions in period: {result['sessions']}",
        "- data: Alpaca SIP 1-minute bars, adjustment=raw",
        "- costs: round-trip bp subtracted per trade",
        "",
    ]
    shadow = result.get("shadow")
    if isinstance(shadow, Mapping):
        experiment = result.get("experiment", {})
        lines += [
            "## Fixed 40-session shadow",
            "",
            f"- common complete sessions: {len(shadow['valid_sessions'])} / {shadow['required_valid_sessions']}",
            f"- scheduled sessions examined: {shadow['scheduled_sessions_examined']}",
            f"- first_received_at: {shadow['first_received_at']}; data latency: {shadow['data_latency_ms']}",
            "- Alpaca Paper trial sessions and fills are a separate record and never enter this shadow sample.",
            "- The 85-session exploration and any sealed window are never mixed with this sample.",
            "- This sample is neither adoption evidence nor reusable for a later confirmation.",
            "- Interim checks contain operational quality only and no P&L.",
            f"- detection target: +{shadow['detection_target_bp_per_day']} bp/day; "
            f"decision threshold: +{shadow['decision_threshold_bp_per_day']} bp/day after costs.",
            "",
        ]
        if isinstance(experiment, Mapping):
            lines += [
                f"Experiment-Manifest-Sha256: {experiment['manifest_sha256']}",
                "Experiment-Test-Look: yes",
                f"- experiment: {experiment['hypothesis_id']}; test look {experiment['test_look']}; cumulative k={experiment['cumulative_k']}",
                "",
            ]
        verdict = result.get("daily_capital", {}).get("shadow_verdict")
        if isinstance(verdict, Mapping):
            lines += [f"- terminal verdict: **{verdict['value']}**", ""]
    exploration_sessions = result.get("exploration_sessions", [])
    if exploration_sessions:
        lines += [
            "## Exploration dates (excluded from validation)",
            "",
            *[f"- {session_date}" for session_date in exploration_sessions],
            "",
        ]
    for row in result["results"]:
        lines += [
            f"## {row['symbol']} - N={row['n']}",
            "",
            "| sessions | scored | trade days | no-trade days | incomplete days |",
            "|---:|---:|---:|---:|---:|",
            f"| {row['sessions']} | {row['scored_days']} | {row['trade_days']} "
            f"| {row['no_trade_days']} | {row['incomplete_days']} |",
            "",
            "| cost bp | total bp | mean bp | win rate | max drawdown bp |",
            "|---:|---:|---:|---:|---:|",
        ]
        for cost in row["costs"]:
            lines.append(
                f"| {cost['cost_bp']} | {cost['total_bp']} | {cost['mean_bp']} "
                f"| {cost['win_rate']} | {cost['max_drawdown_bp']} |"
            )
        lines += [
            "",
            "| date | signal (ET) | entry (ET) | entry price | exit (ET) | exit price | gross bp |",
            "|---|---|---|---:|---|---:|---:|",
        ]
        for trade in row["trades"]:
            lines.append(
                f"| {trade['session_date']} | {trade['signal_time_et']} | {trade['entry_time_et']} "
                f"| {trade['entry_price']} | {trade['exit_time_et']} | {trade['exit_price']} "
                f"| {trade['gross_bp']} |"
            )
            quote = trade.get("quote_evidence")
            if isinstance(quote, Mapping):
                lines.append(
                    f"  - SIP quote comparison: entry ask {quote['entry']['quote_price']} "
                    f"vs bar {quote['entry']['bar_assumed_price']} at {quote['entry']['quote_time_et']}; "
                    f"exit bid {quote['exit']['quote_price']} vs bar {quote['exit']['bar_assumed_price']} "
                    f"at {quote['exit']['quote_time_et']}; first_received_at={quote['first_received_at']}, "
                    f"latency_ms={quote['data_latency_ms']}"
                )
        if row["incomplete"]:
            lines += ["", "Incomplete (unscored) days:", ""]
            lines += [
                f"- {item['session_date']}: {item['reason']}"
                for item in row["incomplete"]
            ]
        lines.append("")
    capital = result.get("daily_capital")
    if isinstance(capital, Mapping):
        sample = capital["sample"]
        lines += [
            "## Daily-capital portfolio and paired H2",
            "",
            "- allocation: QQQ 50%, NVDA 50%; no reallocation; no-signal half stays in cash (0 bp)",
            f"- common complete sessions: {sample['common_complete_sessions']} / {sample['scheduled_sessions']}",
            f"- missing common fraction: {sample['missing_common_fraction']}",
            "- hold if missing common fraction exceeds 0.05",
            f"- bootstrap: circular moving blocks, seed {capital['bootstrap']['seed']}, "
            f"{capital['bootstrap']['replicates']} replicates",
            "",
            "| cost bp | H1 mean | H1 5-session lower | H1 5-session upper | H2 mean | H2 5-session lower | H2 5-session upper |",
            "|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for item in capital["costs"]:
            h1 = item["bootstrap"]["H1"]
            h2 = item["bootstrap"]["H2"]
            ci1 = h1["blocks"]["5"]
            ci2 = h2["blocks"]["5"]
            lines.append(
                f"| {item['cost_bp']} | {h1['mean_bp_per_day']} | "
                f"{ci1['lower_97_5_bp_per_day']} | {ci1['upper_97_5_bp_per_day']} | "
                f"{h2['mean_bp_per_day']} | {ci2['lower_97_5_bp_per_day']} | "
                f"{ci2['upper_97_5_bp_per_day']} |"
            )
        sample_size_plan = capital.get("sample_size_plan")
        if isinstance(sample_size_plan, Mapping):
            primary_cost = next(
                item for item in capital["costs"] if item["cost_bp"] == 10
            )
            lines += [
                "",
                "### Exploration-only prospective sample size (10 bp)",
                "",
                f"- H1 sample SD: {primary_cost['H1_sample_stddev_bp_per_day']} bp/day",
                f"- H2 paired sample SD: {primary_cost['H2_sample_stddev_bp_per_day']} bp/day",
                f"- detectable mean: +{sample_size_plan['detectable_mean_bp_per_day']} bp/day "
                f"({sample_size_plan['effect_above_threshold_bp_per_day']} bp/day above threshold)",
                f"- required sessions: H1={sample_size_plan['required_sessions_by_hypothesis']['H1']}, "
                f"H2={sample_size_plan['required_sessions_by_hypothesis']['H2']}, "
                f"chosen={sample_size_plan['chosen_sessions']}",
                f"- prospective seal: {sample_size_plan['confirmatory_start']}..{sample_size_plan['confirmatory_end']}",
                f"- power={sample_size_plan['power']}, one-sided alpha={sample_size_plan['one_sided_alpha']}",
            ]
        lines += ["", "### H2 decomposition totals (bp of total allocated capital)", ""]
        for item in capital["costs"]:
            totals = item["decomposition_totals_bp"]
            counts = item["decomposition_counts_symbol_days"]
            lines.append(
                f"- {item['cost_bp']} bp: both-trade entry delay {totals['both_trade_entry_delay']}; "
                f"N=1-only avoided P&L {totals['n1_only_avoided_pnl']}; "
                f"saved cost {totals['n1_only_saved_cost']}; no-trade {totals['no_trade']}; "
                f"difference {totals['difference']} "
                f"(symbol-days both-trade={counts['both_trade']}, N=1-only={counts['n1_only']}, "
                f"no-trade={counts['no_trade']})"
            )
        decision = capital["decision"]
        sensitivity = decision["cost_sensitive_sign_flip_at_25bp"]
        if isinstance(shadow, Mapping):
            h1_status = decision["H1_descriptive"]
            h2_status = decision["H2_descriptive"]
            n2_label = "nonnegative for separate-confirmation consideration"
        else:
            h1_status = decision["H1"]
            h2_status = decision["H2"]
            n2_label = "adoptable on H2 alone"
        lines += [
            "",
            "### Registered decision rule",
            "",
            f"- 10 bp decision threshold: +{decision['target_bp_per_day']} bp/day; H1 {h1_status}; H2 {h2_status}",
            f"- N=2 absolute mean at 10 bp: {decision['n2_absolute_mean_bp_per_day_at_10bp']} bp/day; "
            f"{n2_label}: "
            f"{decision['n2_nonnegative_for_separate_confirmation'] if isinstance(shadow, Mapping) else decision['n2_adoptable_on_h2_alone']}",
            f"- 25 bp sign flip: H1={sensitivity['H1']}, N=2 absolute={sensitivity['N2_absolute']}",
            f"- missing common sessions hold: {decision['hold_for_missing_common_sessions']}",
        ]
        lines += ["", "### Excluded sessions by symbol", ""]
        for symbol, excluded in sample["excluded_by_symbol"].items():
            lines.append(
                f"- {symbol}: "
                + (
                    ", ".join(
                        f"{item['session_date']} ({item['reason']})"
                        for item in excluded
                    )
                    if excluded
                    else "none"
                )
            )
        lines.append("")
    return "\n".join(lines)


def write_shadow_operations(
    out_dir: Path,
    *,
    start: date,
    through: date,
    scheduled: Sequence[date],
    common_sessions: Sequence[date],
    excluded: Mapping[str, Sequence[Mapping[str, str]]],
    target_sessions: int,
) -> None:
    """Write interim operational coverage only, without signal or P&L fields."""
    out_dir.mkdir(parents=True, exist_ok=False)
    payload = {
        "schema": "orb-replay-shadow-operations/v1",
        "period": {"start": start.isoformat(), "through": through.isoformat()},
        "scheduled_sessions_examined": len(scheduled),
        "required_common_complete_sessions": target_sessions,
        "common_complete_sessions": [day.isoformat() for day in common_sessions],
        "common_complete_count": len(common_sessions),
        "excluded_by_symbol": {
            symbol: list(rows) for symbol, rows in sorted(excluded.items())
        },
        "first_received_at": "unavailable",
        "data_latency_ms": "unavailable",
        "pnl_evaluated": False,
    }
    (out_dir / "operations.json").write_text(
        json.dumps(payload, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    (out_dir / "report.md").write_text(
        "# ORB shadow operational quality\n\n"
        f"- period: {start.isoformat()}..{through.isoformat()} ET\n"
        f"- common complete sessions: {len(common_sessions)} / {target_sessions}\n"
        f"- scheduled sessions examined: {len(scheduled)}\n"
        "- first_received_at: unavailable; data latency: unavailable\n"
        "- no signals or P&L were evaluated in this interim check.\n"
        "- the 85-session exploration and any sealed window remain separate.\n"
        "- Alpaca Paper trial sessions and fills are a separate record and never enter this shadow sample.\n",
        encoding="utf-8",
    )


def write_outputs(
    out_dir: Path, *, result: Mapping[str, Any], manifest: Mapping[str, Any]
) -> list[Path]:
    """Write ``result.json``, ``report.md`` and ``manifest.json`` into ``out_dir``."""
    # Claim the destination exactly once. A replay is an immutable artifact;
    # callers must choose a new run id rather than replacing prior evidence.
    out_dir.mkdir(parents=True, exist_ok=False)
    written = []
    for name, body in (
        ("result.json", json.dumps(result, indent=2, sort_keys=True) + "\n"),
        ("report.md", render_markdown(result)),
        ("manifest.json", json.dumps(manifest, indent=2, sort_keys=True) + "\n"),
    ):
        path = out_dir / name
        with path.open("x", encoding="utf-8") as stream:
            stream.write(body)
        written.append(path)
    return written


def marker_path(out_dir: Path) -> Path:
    """The validation marker sits next to the output directory, not inside it."""
    return out_dir.parent / f"{out_dir.name}.validation-marker.json"


def open_validation_marker(out_dir: Path, *, marker_base: Path | None = None) -> int:
    """Record a validation run before any fetch. Returns this run's index (1 = first)."""
    marker_base = marker_base or out_dir
    path = marker_path(marker_base)
    output_name = marker_base.name
    with _marker_lock(path):
        marker = _read_marker(path, output_name)
        previous = marker["run_count"] if marker is not None else 0
        run_count = previous + 1
        _write_marker(path, output_name, run_count, "started")
        return run_count


def validate_validation_marker(
    out_dir: Path, *, marker_base: Path | None = None
) -> None:
    """Check an existing marker without allocating a run or changing its bytes."""
    marker_base = marker_base or out_dir
    path = marker_path(marker_base)
    with _marker_lock(path):
        _read_marker(path, marker_base.name)


def close_validation_marker(
    out_dir: Path,
    run_count: int,
    status: str,
    *,
    marker_base: Path | None = None,
) -> None:
    marker_base = marker_base or out_dir
    path = marker_path(marker_base)
    with _marker_lock(path):
        marker = _read_marker(path, marker_base.name)
        if (
            marker is not None
            and marker["run_count"] == run_count
            and marker["status"] == "started"
        ):
            _write_marker(path, marker_base.name, run_count, status)


@contextmanager
def _marker_lock(path: Path):
    """Serialize marker allocation and completion across local processes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _read_marker(path: Path, output_name: str) -> dict[str, Any] | None:
    try:
        marker = json.loads(path.read_text(encoding="utf-8"))
        if (
            type(marker) is not dict
            or marker.get("schema") != MARKER_SCHEMA
            or marker.get("output") != output_name
            or type(marker.get("run_count")) is not int
            or marker["run_count"] < 1
            or marker.get("status") not in {"started", "completed", "failed"}
            or not isinstance(marker.get("updated_at"), str)
        ):
            raise ValueError("marker fields do not match the validation schema")
        return marker
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError, TypeError) as exc:
        raise ValueError(f"validation marker is unreadable or invalid: {path}") from exc


def _write_marker(path: Path, output_name: str, run_count: int, status: str) -> None:
    body = {
        "schema": MARKER_SCHEMA,
        "output": output_name,
        "run_count": run_count,
        "status": status,
        "updated_at": datetime.now(UTC).isoformat(),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(body, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        temporary.unlink(missing_ok=True)
