#!/usr/bin/env python3
"""Compute training-only UNUM input statistics on a TACC CPU node."""
import argparse
import json
from pathlib import Path

from train_unum_buckets import (atomic_json, count_windows, fit_input_stats,
                                input_stats_signature, schema, validation_runs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset', type=Path, required=True)
    parser.add_argument('--bucket-features', type=Path, default=None)
    parser.add_argument('--output', type=Path, default=None)
    parser.add_argument('--batch-size', type=int, default=256)
    parser.add_argument('--validation-fraction', type=float, default=.1)
    parser.add_argument('--seed', type=int, default=2026)
    args = parser.parse_args()
    dataset = args.dataset.resolve()
    selected = None
    if args.bucket_features is not None:
        value = json.loads(args.bucket_features.read_text())
        selected = set(value['selectedFeatures'] if isinstance(value, dict) else value)
    index, names, bucket, direct, _, _ = schema(dataset, selected)
    validation, _ = validation_runs(dataset, index, args.validation_fraction, args.seed)
    counts = count_windows(dataset, index, validation)
    stats = fit_input_stats(dataset, index, validation, bucket, direct,
                            args.batch_size, counts['train'], names)
    output = args.output or dataset/'training-input-stats.json'
    atomic_json(output, dict(signature=input_stats_signature(
        dataset, index, validation, bucket, direct), stats=stats))
    print(f'wrote {output} from {counts["train"]} training windows')


if __name__ == '__main__':
    main()
