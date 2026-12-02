#!/usr/bin/env python3
"""Fold 5 ms metric snapshots into tokens.

The ns-3 run keeps writing one TCP row every 5 ms. This script reads those
rows (and optional SINR traces) and writes one token per window. The window
comes from output.token* in config.json.

Base-RTT aggregation (default for TCP):
  1. Size each window from the **current** base RTT at
     the first sample of the buffer (not locked for the whole flow).
  2. Accumulate fine-grained samples until wall time >= that window RTT.
  3. Collapse the buffer with a **time-weighted mean**
     ``sum(feature * dt) / sum(dt)`` (``ca_state`` = mode).
  4. Emit one token without the RTT used to define its boundary.

Fixed-time tokens retain the latest measured ``base_rtt`` in each window.

UDP RTT aggregation uses ``tokenRttColumn=pdcp_2xdelay``: twice the latest
completed one-second mean DL PDCP SDU delay (``DRB.RlcSduDelayDl_us``), held
across 5 ms samples until the next KPI bin. Missing delay bins fall back to
``tokenMissingRttS``.

Set ``output.tokenRttLock`` true to freeze base RTT from the first sample
(UNUM CC runtime). Set ``tokenRttColumn`` to ``srtt`` to size windows on
smoothed RTT. ``tokenAggregate`` may be ``weighted`` (default), ``mean``, or
``last``.
"""

import argparse
import bisect
import csv

from metric_io import read_commented_csv
import json
import math
import sys
from pathlib import Path


BASE_RTT_ALIASES = ("base_rtt", "minrtt", "min_rtt")
PDCP_2XDELAY_COLUMN = "pdcp_2xdelay"
PDCP_DELAY_KPI_COLUMN = "DRB.RlcSduDelayDl_us"


def load_config(path):
    """Load the experiment JSON using the standard decoder; return its nested configuration
    dictionary.
    """
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def cfg_get(root, dotted, default=None):
    """Follow a dotted key through nested dictionaries, returning the supplied default if any
    component is absent.
    """
    node = root
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node


def read_csv(path):
    """Decode numeric metric rows with the shared comment-aware reader, then sort them by
    simulation time.
    """
    fields, rows = read_commented_csv(Path(path))
    rows.sort(key=lambda row: row["time_s"])
    return fields, rows


def attach_sinr_means(tokens, sinr_dl, sinr_ul):
    """Use the mean of PHY reports in each token, carrying the last token mean through gaps.

    Reports at a token's end belong to the next token. A direction remains missing
    until its first in-token report, including across empty fixed-time windows.
    """
    for key, samples in (("sinr_dl_db", sinr_dl), ("sinr_ul_db", sinr_ul)):
        reports = []
        for row in samples:
            try:
                time_s, value = float(row["time_s"]), float(row["sinr_db"])
            except (KeyError, TypeError, ValueError):
                continue
            if math.isfinite(time_s) and math.isfinite(value):
                reports.append((microseconds(time_s), value))
        reports.sort(key=lambda item: item[0])
        times = [time_us for time_us, _ in reports]
        last_mean = None
        for token in tokens:
            start_us = microseconds(token["t_start_s"])
            end_us = microseconds(token["t_end_s"])
            left = bisect.bisect_left(times, start_us)
            right = bisect.bisect_left(times, end_us)
            values = [value for _, value in reports[left:right]]
            if values:
                last_mean = sum(values) / len(values)
            token[key] = last_mean
    return tokens


def microseconds(seconds):
    """Round a seconds value to integer microseconds so token boundary comparisons avoid
    floating-point drift.
    """
    return int(round(seconds * 1e6))


def mean(values):
    """Average the observed values, excluding None entries; return None when the window contains
    no observations.
    """
    present = [value for value in values if value is not None and math.isfinite(float(value))]
    if not present:
        return None
    return sum(present) / len(present)


def weighted_mean(values, weights):
    """Average observed values using positive time weights; if their total is zero, use the
    arithmetic mean of the observed values.
    """
    total_w = 0.0
    total = 0.0
    present = 0
    fallback = []
    for value, weight in zip(values, weights):
        if value is None or not math.isfinite(float(value)):
            continue
        fallback.append(value)
        present += 1
        if weight > 0:
            total += float(value) * weight
            total_w += weight
    if present == 0:
        return None
    if total_w < 1e-15:
        return sum(fallback) / len(fallback)
    return total / total_w


def most_frequent(values):
    """Count the observed values and choose the most frequent; resolve equal counts in favor of
    the value appearing latest in the window.
    """
    present = [value for value in values if value is not None]
    if not present:
        return None
    counts = {}
    for value in present:
        counts[value] = counts.get(value, 0) + 1
    best = None
    best_count = -1
    for value in present:
        count = counts[value]
        if count >= best_count:
            best = value
            best_count = count
    return best


def _finite_positive(value):
    """Parse a numeric cell and return it only when it is finite and positive."""
    if value is None or value == '':
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def annotate_pdcp_2xdelay(tcp_rows, kpi_rows, seconds_per_unit=0.1):
    """Stamp each sample with 2× the latest completed 1 s DL PDCP delay average.

    ``DRB.RlcSduDelayDl_us`` is one-way PDCP→PDCP completion delay for the
    primary UE. Twice that delay, converted into Sage RTT units
    (``seconds_per_unit``, default 0.1 s), is written as ``pdcp_2xdelay``.
    Samples before the first finite KPI delay leave the column unset so fold
    can fall back to ``tokenMissingRttS``.
    """
    if seconds_per_unit <= 0:
        raise ValueError('tokenRttSecondsPerUnit must be positive')
    series = []
    for row in kpi_rows:
        ue = row.get('ue_index')
        if ue is not None and str(ue).strip() not in ('0', '0.0'):
            continue
        delay_us = _finite_positive(row.get(PDCP_DELAY_KPI_COLUMN))
        try:
            time_s = float(row.get('time_s'))
        except (TypeError, ValueError):
            continue
        if delay_us is None or not math.isfinite(time_s):
            continue
        series.append((time_s, delay_us))
    series.sort(key=lambda item: item[0])
    times = [item[0] for item in series]
    for row in tcp_rows:
        try:
            sample_t = float(row.get('time_s'))
        except (TypeError, ValueError):
            row[PDCP_2XDELAY_COLUMN] = None
            continue
        if not math.isfinite(sample_t):
            row[PDCP_2XDELAY_COLUMN] = None
            continue
        index = bisect.bisect_right(times, sample_t) - 1
        if index < 0:
            row[PDCP_2XDELAY_COLUMN] = None
            continue
        rtt_s = 2.0 * series[index][1] * 1e-6
        row[PDCP_2XDELAY_COLUMN] = rtt_s / seconds_per_unit


def load_kpi_rows(path):
    """Read primary-UE KPI rows as strings (ue_index must stay discrete)."""
    with Path(path).open(newline='', encoding='utf-8') as handle:
        return list(csv.DictReader(handle))


def window_rtt_units(row, rtt_column):
    """RTT used to size tokens, in the same Sage units as ``srtt``.

    ``base_rtt`` is the measured minimum RTT. Legacy ``minrtt`` traces can
    supply the same measurement. ``pdcp_2xdelay`` and other names are read as plain
    columns on the row (non-finite / non-positive → 0).
    """
    if rtt_column in BASE_RTT_ALIASES:
        for name in BASE_RTT_ALIASES:
            value = _finite_positive(row.get(name))
            if value is not None:
                return value
        if any(name in row for name in BASE_RTT_ALIASES):
            return 0.0
        srtt = _finite_positive(row.get("srtt"))
        rtt_rate = _finite_positive(row.get("rtt_rate"))
        return srtt * rtt_rate if srtt is not None and rtt_rate is not None else 0.0
    value = _finite_positive(row.get(rtt_column))
    return 0.0 if value is None else value


def sample_dts_s(times_us):
    """Compute seconds since each preceding timestamp, using the next gap for the first sample or
    5 ms for a singleton and flooring gaps at one microsecond.
    """
    if not times_us:
        return []
    dts = []
    for i, t_us in enumerate(times_us):
        if i == 0:
            if len(times_us) > 1:
                dts.append(max(1e-6, (times_us[1] - t_us) / 1e6))
            else:
                dts.append(0.005)
        else:
            dts.append(max(1e-6, (t_us - times_us[i - 1]) / 1e6))
    return dts


def collapse_group(group, dts, feature_keys, aggregate):
    """Build one token from a sample group: record its time span, use mode for congestion state,
    and aggregate other fields by the selected mean/last rule.
    """
    start_us = microseconds(group[0]["time_s"])
    end_us = microseconds(group[-1]["time_s"]) + microseconds(dts[-1])
    token = {
        "token": None,  # filled by caller
        "t_start_s": start_us / 1e6,
        "t_end_s": end_us / 1e6,
        "window_s": (end_us - start_us) / 1e6,
        "n_samples": float(len(group)),
    }
    for key in feature_keys:
        series = [row[key] for row in group]
        if key == "base_rtt":
            token[key] = next((value for value in reversed(series)
                               if _finite_positive(value) is not None), None)
        elif key in ("sent_bytes", "acked_bytes", "lost_bytes"):
            observed = [float(value) for value in series if value is not None and
                        math.isfinite(float(value))]
            token[key] = sum(observed) if observed else None
        elif key == "ca_state":
            token[key] = most_frequent(series)
        elif aggregate == "last":
            token[key] = series[-1]
        elif aggregate == "mean":
            token[key] = mean(series)
        else:
            token[key] = weighted_mean(series, dts)
    return token


def fold(tcp_rows, feature_keys, sinr_dl, sinr_ul, cfg):
    """Partition time-sorted TCP rows into fixed or RTT-sized windows, aggregate each signal with
    its configured rule, and attach available SINR samples.
    """
    mode = cfg_get(cfg, "output.tokenMode", "rtt")
    fixed_s = float(cfg_get(cfg, "output.tokenFixedS", 0.1))
    min_s = float(cfg_get(cfg, "output.tokenMinS", 0.005))
    missing_rtt_s = float(cfg_get(cfg, "output.tokenMissingRttS", min_s))
    aggregate = cfg_get(cfg, "output.tokenAggregate", "weighted")
    rtt_column = cfg_get(cfg, "output.tokenRttColumn", "base_rtt")
    seconds_per_unit = float(cfg_get(cfg, "output.tokenRttSecondsPerUnit", 0.1))
    lock_rtt = bool(cfg_get(cfg, "output.tokenRttLock", False))
    if mode not in ("rtt", "fixed"):
        raise SystemExit(f"output.tokenMode must be rtt or fixed, got {mode}")
    if mode == 'fixed' and fixed_s <= 0:
        raise ValueError('fixed token interval must be positive')
    if aggregate not in ("weighted", "mean", "last"):
        raise SystemExit(
            f"output.tokenAggregate must be weighted, mean, or last, got {aggregate}"
        )

    feature_keys = [key for key in feature_keys
                    if key not in ("minrtt", "min_rtt", "last_rtt_sample", "lost",
                                   "time_delta", "tcp_rtt_update_age_s", "rtt_update_count",
                                   "sinr_dl_db", "sinr_ul_db")
                    and (mode == "fixed" or key != "base_rtt")]
    if mode == "fixed" and "base_rtt" not in feature_keys:
        feature_keys.insert(0, "base_rtt")
    for row in tcp_rows:
        if _finite_positive(row.get("base_rtt")) is None:
            units = window_rtt_units(row, "base_rtt")
            row["base_rtt"] = units if units > 0 else None

    times_us = [microseconds(row["time_s"]) for row in tcp_rows]
    dts = sample_dts_s(times_us)
    tokens = []
    count = len(tcp_rows)

    if mode == "fixed":
        # A shared wall-clock grid retains failed connections and reconnect gaps.
        # Empty windows contain missing measurements, never invented zeros.
        start_s = cfg_get(cfg, 'time.warmUp', 0) + cfg_get(cfg, 'time.measureStart', 0)
        end_s = (cfg_get(cfg, 'time.simTime', 0) - cfg_get(cfg, 'time.appDrain', 0)
                 - cfg_get(cfg, 'time.measureEnd', 0))
        if end_s <= start_s:
            raise ValueError('fixed tokens require a positive configured measurement window')
        index = 0
        start_us = microseconds(start_s)
        stop_us = microseconds(end_s)
        while start_us + microseconds(fixed_s) <= stop_us:
            end_us = start_us + microseconds(fixed_s)
            while index < count and times_us[index] < start_us:
                index += 1
            group = []
            group_dts = []
            while index < count and times_us[index] < end_us:
                group.append(tcp_rows[index])
                group_dts.append(dts[index])
                index += 1
            if group:
                token = collapse_group(group, group_dts, feature_keys, aggregate)
            else:
                token = {key: None for key in feature_keys}
                token['n_samples'] = 0
            token['t_start_s'] = start_us / 1e6
            token["token"] = float(len(tokens))
            token["t_end_s"] = end_us / 1e6
            token["window_s"] = (end_us - start_us) / 1e6
            tokens.append(token)
            start_us = end_us
        return attach_sinr_means(tokens, sinr_dl, sinr_ul)

    # RTT mode: accumulate until the measured base RTT for this window.
    locked_units = None
    locked_window_s = None
    buffer = []
    buffer_dts = []
    accumulated_s = 0.0
    index = 0
    while index < count:
        row = tcp_rows[index]
        dt = dts[index]
        if locked_units is None or not lock_rtt:
            units = window_rtt_units(row, rtt_column)
            window_s = max(min_s, units * seconds_per_unit) if units > 0 else missing_rtt_s
            if lock_rtt:
                locked_units = units if units > 0 else None
                locked_window_s = window_s
            else:
                # Re-size every token from the first sample of the new buffer.
                if not buffer:
                    locked_units = units if units > 0 else None
                    locked_window_s = window_s
        target_s = locked_window_s if locked_window_s is not None else min_s

        buffer.append(row)
        buffer_dts.append(dt)
        accumulated_s += dt
        index += 1

        if accumulated_s + 1e-15 >= target_s:
            end_us = microseconds(buffer[-1]["time_s"])
            token = collapse_group(buffer, buffer_dts, feature_keys, aggregate)
            token["token"] = float(len(tokens))
            # Report the target window length UNUM aimed for (not just span of samples).
            token["window_s"] = target_s
            token["t_end_s"] = token["t_start_s"] + target_s
            tokens.append(token)
            buffer = []
            buffer_dts = []
            accumulated_s = 0.0
            if not lock_rtt:
                locked_units = None
                locked_window_s = None

    # Drop a trailing partial window (UNUM only emits when the base-RTT budget fills).
    return attach_sinr_means(tokens, sinr_dl, sinr_ul)


def write_tokens(path, tokens, feature_keys, cfg):
    """Write token timing and aggregated metrics to CSV with comments recording the tokenization
    configuration.
    """
    mode = cfg_get(cfg, "output.tokenMode", "rtt")
    aggregate = cfg_get(cfg, "output.tokenAggregate", "weighted")
    rtt_column = cfg_get(cfg, "output.tokenRttColumn", "base_rtt")
    lock_rtt = bool(cfg_get(cfg, "output.tokenRttLock", False))
    feature_keys = [key for key in feature_keys
                    if key not in ("lost", "time_delta", "tcp_rtt_update_age_s",
                                   "rtt_update_count", "sinr_dl_db", "sinr_ul_db")]
    # Stable header: timing, selected measurements, then SINR.
    header = ["token", "t_start_s", "t_end_s", "window_s", "n_samples"]
    header.extend(feature_keys)
    header.extend(["sinr_dl_db", "sinr_ul_db"])
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(
            f"# One token per window. mode={mode} aggregate={aggregate} "
            f"rtt_column={rtt_column} lock_rtt={bool(lock_rtt)}. "
            "base_rtt windows use the current measured minimum unless lock_rtt; "
            "pdcp_2xdelay windows use 2x the latest 1 s DL PDCP delay average; "
            "time-weighted mean (ca_state=mode). "
            "SINR is the mean of PHY reports in each token, carrying the last token mean when no reports arrive.\n"
        )
        writer = csv.DictWriter(handle, fieldnames=header, extrasaction="ignore")
        writer.writeheader()
        for token in tokens:
            writer.writerow(
                {
                    key: "" if token.get(key) is None else token.get(key, "")
                    for key in header
                }
            )


def main():
    """Parse raw TCP/SINR paths and token settings, fold the traces into windows, and write the
    resulting token CSV.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        default="scratch/sat-bs-handset/config/config.json",
        help="config.json (output.token* keys)",
    )
    parser.add_argument("--tcp", required=True, help="5 ms TCP snapshot CSV")
    parser.add_argument("--sinr-dl", default="", help="downlink SINR CSV")
    parser.add_argument("--sinr-ul", default="", help="uplink SINR CSV")
    parser.add_argument("--out", required=True, help="token CSV to write")
    args = parser.parse_args()

    cfg = load_config(args.config)
    tcp_fields, tcp_rows = read_csv(args.tcp)
    mode = cfg_get(cfg, "output.tokenMode", "rtt")
    feature_keys = [key for key in tcp_fields
                    if key not in ("time_s", "minrtt", "min_rtt", "last_rtt_sample", "lost",
                                   "time_delta", "tcp_rtt_update_age_s", "rtt_update_count",
                                   "sinr_dl_db", "sinr_ul_db")
                    and (mode == "fixed" or key != "base_rtt")]
    if mode == "fixed" and "base_rtt" not in feature_keys:
        feature_keys.insert(0, "base_rtt")
    rtt_column = cfg_get(cfg, "output.tokenRttColumn", "base_rtt")
    if mode == "rtt" and rtt_column == PDCP_2XDELAY_COLUMN:
        tcp_path = Path(args.tcp)
        kpi_path = tcp_path.parent / (tcp_path.name.removesuffix("-tcp.csv") + "-kpis.csv")
        if not kpi_path.exists():
            raise SystemExit(f"pdcp_2xdelay token sizing requires {kpi_path}")
        annotate_pdcp_2xdelay(
            tcp_rows,
            load_kpi_rows(kpi_path),
            float(cfg_get(cfg, "output.tokenRttSecondsPerUnit", 0.1)),
        )
    _, sinr_dl = read_csv(args.sinr_dl) if args.sinr_dl else ([], [])
    _, sinr_ul = read_csv(args.sinr_ul) if args.sinr_ul else ([], [])
    tokens = fold(tcp_rows, feature_keys, sinr_dl, sinr_ul, cfg)
    out = Path(args.out)
    write_tokens(out, tokens, feature_keys, cfg)
    print(f"tokens={len(tokens)} out={out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
