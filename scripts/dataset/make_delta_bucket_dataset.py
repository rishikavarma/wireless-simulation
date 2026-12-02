#!/usr/bin/env python3
"""Make paired raw-value change tokens from a finalized window dataset.

Each delta is value[t] - value[t-1] within one run. The first token and either
missing endpoint produce a missing delta. Edges use training windows only and
give exact zero its own bucket. Original continuous values remain context inputs.
This command prepares data; it never starts model training.
"""
import argparse
import json
from pathlib import Path

import numpy as np

from dataset_storage import atomic_json, atomic_npz


def delta_values(values):
    result = np.full(values.shape, np.nan, dtype=np.float64)
    previous, current = values[:-1], values[1:]
    valid = np.isfinite(previous) & np.isfinite(current)
    np.subtract(current, previous, out=result[1:], where=valid)
    return result


def signed_edges(values, buckets):
    """Quantiles on both signs, with a separate exact-zero class."""
    if buckets < 3:
        raise ValueError('at least three delta buckets are required')
    values = values[np.isfinite(values)]
    negative = values[values < 0]
    positive = values[values > 0]
    negative_classes = (buckets - 1) // 2
    positive_classes = buckets - 1 - negative_classes
    def quantiles(plane, classes):
        if len(plane) == 0 or classes < 2:
            return []
        return np.unique(np.quantile(plane, np.arange(1, classes)/classes)).tolist()
    # searchsorted(..., side='right') places zero between these two edges.
    return (quantiles(negative, negative_classes) + [0.0, float(np.nextafter(0.0, 1.0))]
            + quantiles(positive, positive_classes))


def make(source, output, num_buckets=50, fit_samples=50000, seed=2026):
    source, output = source.resolve(), output.resolve()
    if output == source or output.is_relative_to(source):
        raise ValueError('output must be outside the source dataset')
    if output.exists() and any(output.iterdir()):
        raise ValueError('output directory must be empty')
    index = json.loads((source/'dataset-index.json').read_text())
    if index.get('format') != 'sharded-npz-v1' or not (source/'post-complete.json').is_file():
        raise ValueError('source must be a finalized sharded window dataset')
    if 'validation' not in index['splits']:
        raise ValueError('source must have explicit train/validation/test splits')
    archive_root = Path(index['sourceDataset'])
    if not archive_root.is_absolute():
        archive_root = (source/archive_root).resolve()
    token_index = json.loads((archive_root/'token-runs-index.json').read_text())
    source_names = list(token_index['sourceFeatures'])
    absolute_names = list(index['feature_names'])
    if len(source_names) != len(absolute_names):
        raise ValueError('source window and continuous archive schemas differ')
    metrics = [name for name in source_names if name != 'is_udp']
    metric_columns = [source_names.index(name) for name in metrics]
    sequence_length = int(index['context']) + int(index['future'])
    masks = {run: np.zeros(entry['tokens'], dtype=bool)
             for run, entry in token_index['runs'].items()}
    for shard in index['splits']['train']['shards']:
        with np.load(source/shard['path'], allow_pickle=False) as saved:
            if list(saved['feature_names']) != absolute_names:
                raise ValueError('source shard feature schema changed')
            for run, start in zip(saved['run_ids'], saved['token_starts']):
                run = str(run)
                start = int(start)
                if run not in masks or start < 0 or start+sequence_length > len(masks[run]):
                    raise ValueError('invalid training window location')
                masks[run][start:start+sequence_length] = True
    train_tokens = sum(mask.sum() for mask in masks.values())
    if train_tokens == 0:
        raise ValueError('training split has no tokens')
    rng = np.random.default_rng(seed)
    probability = min(1., fit_samples/train_tokens)
    samples = {name: [] for name in metrics}
    for run, mask in masks.items():
        if not mask.any():
            continue
        with np.load(archive_root/token_index['runs'][run]['path'], allow_pickle=False) as saved:
            if list(saved['source_feature_names']) != source_names:
                raise ValueError('continuous archive feature schema changed')
            changes = delta_values(saved['continuous'])
        chosen = np.flatnonzero(mask & (rng.random(len(mask)) < probability))
        for name, column in zip(metrics, metric_columns):
            samples[name].append(changes[chosen, column])
    edges = {f'delta_{name}': signed_edges(np.concatenate(samples[name]), num_buckets)
             for name in metrics}
    columns = [f'delta_{name}_bucket' for name in metrics]
    columns += [f'value_{name}' for name in source_names]
    output.mkdir(parents=True, exist_ok=True)
    def run_tokens(run):
        entry = token_index['runs'][run]
        with np.load(archive_root/entry['path'], allow_pickle=False) as saved:
            if list(saved['source_feature_names']) != source_names:
                raise ValueError('continuous archive feature schema changed')
            values = np.asarray(saved['continuous'], dtype=np.float64)
            changes = delta_values(values)
        tokens = np.full((len(values), len(columns)), np.nan, dtype=np.float32)
        for j, (name, column) in enumerate(zip(metrics, metric_columns)):
            plane = changes[:, column]
            valid = np.isfinite(plane)
            tokens[valid, j] = np.searchsorted(edges[f'delta_{name}'], plane[valid],
                                                 side='right')
        tokens[:, len(metrics):] = values
        return tokens
    new_index = dict(index)
    new_index['sourceDataset'] = str(archive_root)
    new_index['sourceWindowDataset'] = str(source)
    new_index['feature_names'] = columns
    new_index['source_feature_names'] = source_names
    new_index['tokenization'] = dict(mode='delta-bucket', sourceMode=index.get('tokenization', {}).get('mode'),
                                     definition='value[t] - value[t-1] within run',
                                     zeroBucket='exact zero; negatives and positives use separate training quantiles',
                                     absoluteContext='continuous original metric values',
                                     fitSplit='train', fitSamples=fit_samples, seed=seed)
    new_index['splits'] = {}
    for split, split_entry in index['splits'].items():
        new_entry = dict(split_entry)
        new_entry['shards'] = []
        for shard in split_entry['shards']:
            with np.load(source/shard['path'], allow_pickle=False) as saved:
                if list(saved['feature_names']) != absolute_names:
                    raise ValueError('source shard feature schema changed')
                run_ids = saved['run_ids']
                starts = saved['token_starts']
                # Cache only this shard's runs, not the whole campaign.
                shard_runs = {str(run): run_tokens(str(run)) for run in np.unique(run_ids)}
                sequences = np.stack([shard_runs[str(run)][int(start):int(start)+sequence_length]
                                      for run, start in zip(run_ids, starts)])
                if sequences.shape[0] != shard['windows']:
                    raise ValueError('source shard window count changed')
                filename = shard['path']
                atomic_npz(output/filename, sequences=sequences,
                           context_tokens=sequences[:, :index['context']],
                           prediction_tokens=sequences[:, index['context']:],
                           feature_names=np.asarray(columns), run_ids=run_ids,
                           token_starts=starts, truncated=saved['truncated'])
            new_entry['shards'].append(dict(shard))
        new_index['splits'][split] = new_entry
    atomic_json(output/'dataset-boundaries.json', edges)
    atomic_json(output/'dataset-index.json', new_index)
    atomic_json(output/'post-complete.json', json.loads((source/'post-complete.json').read_text()))
    return new_index


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True, help='finalized absolute window dataset')
    parser.add_argument('--output', type=Path, required=True, help='new delta window dataset')
    parser.add_argument('--num-buckets', type=int, default=50)
    parser.add_argument('--fit-samples', type=int, default=50000)
    parser.add_argument('--seed', type=int, default=2026)
    args = parser.parse_args()
    if args.fit_samples < 1:
        parser.error('--fit-samples must be positive')
    make(args.source, args.output, args.num_buckets, args.fit_samples, args.seed)
