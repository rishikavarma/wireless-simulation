#!/usr/bin/env python3
"""Extend saved 10+10 windows while preserving their future and split.

The existing overlapping windows reconstruct the token series for each run.
Each output row keeps the source row's future tokens, run, and split; rows
without a complete longer history are omitted. Run on a TACC CPU node.
"""

import argparse
import json
from pathlib import Path

import numpy as np

from dataset_storage import atomic_json, atomic_npz

SPLITS = ('train', 'validation', 'test')


def build(source, output, contexts):
    source = source.resolve()
    index = json.loads((source / 'dataset-index.json').read_text())
    old_context = int(index['context'])
    future = int(index['future'])
    if index['splitUnit'] != 'sample' or old_context != 10 or future != 10:
        raise ValueError('source must be a sample-split 10+10 windows dataset')
    if not (source / 'post-complete.json').is_file():
        raise ValueError('source dataset is incomplete')
    if any(context <= old_context for context in contexts):
        raise ValueError('every context must exceed the source context')
    source_shards = {split: {Path(item['path']).stem: item
                             for item in index['splits'][split]['shards']}
                     for split in SPLITS}
    groups = sorted(set().union(*(set(parts) for parts in source_shards.values())))
    run_groups = {}
    for split in SPLITS:
        for group, item in source_shards[split].items():
            for run in item['runs']:
                if run in run_groups and run_groups[run] != group:
                    raise ValueError(f'run {run} occurs in different shard groups')
                run_groups[run] = group
    results = {}
    for context in contexts:
        dest = output / f'windows-c{context}-p{future}'
        dest.mkdir(parents=True, exist_ok=True)
        result = {key: value for key, value in index.items() if key != 'splits'}
        result.update(context=context, sourceDataset=str(source),
                      historyExtension=dict(sourceContext=old_context,
                          sourceIndex=str(source / 'dataset-index.json'),
                          futureAnchor='source window target start',
                          splitAssignment='same as source anchor window'),
                      splits={split: dict(runs=[], windows=0, shards=[])
                              for split in SPLITS})
        results[context] = (dest, result)
    for group in groups:
        arrays = {}
        by_run = {}
        for split in SPLITS:
            item = source_shards[split].get(group)
            if item is None:
                continue
            with np.load(source / item['path'], allow_pickle=False) as saved:
                seq = saved['sequences'].copy()
                ids = saved['run_ids'].copy()
                starts = saved['token_starts'].copy()
                features = saved['feature_names'].copy()
            if len(seq) != item['windows'] or seq.shape[1] != old_context + future:
                raise ValueError(f'corrupt source shard: {item["path"]}')
            if not np.array_equal(features, index['feature_names']):
                raise ValueError('feature schema mismatch')
            arrays[split] = (seq, ids, starts)
            for run in np.unique(ids):
                mask = ids == run
                by_run.setdefault(str(run), dict(group=group, rows=[]))['rows'].append(
                    (split, np.flatnonzero(mask)))
        # A run must not occur in a different shard group in any split.
        for run, info in by_run.items():
            pieces = [(split, arrays[split][0][rows], arrays[split][2][rows])
                      for split, rows in info['rows']]
            length = max(int(starts.max()) + old_context + future
                         for _, _, starts in pieces)
            tokens = np.empty((length, len(features)), dtype=pieces[0][1].dtype)
            covered = np.zeros(length, dtype=bool)
            for _, seq, starts in pieces:
                for values, start in zip(seq, starts):
                    start = int(start)
                    stop = start + old_context + future
                    common = covered[start:stop]
                    if common.any() and not np.array_equal(
                            tokens[start:stop][common], values[common], equal_nan=True):
                        raise ValueError(f'inconsistent overlap for {run} at {start}')
                    tokens[start:stop] = values
                    covered[start:stop] = True
            for context in contexts:
                dest, result = results[context]
                for split, seq, starts in pieces:
                    begin = starts.astype(np.int64) + old_context - context
                    valid = begin >= 0
                    valid &= np.array([covered[max(0, b):max(0, b) + context + future].all()
                                       if b >= 0 else False for b in begin])
                    if not valid.any():
                        continue
                    chosen = begin[valid]
                    expanded = tokens[chosen[:, None] + np.arange(context + future)]
                    if not np.array_equal(expanded[:, context:], seq[valid, old_context:],
                                          equal_nan=True):
                        raise ValueError(f'future changed for {run}')
                    result['splits'][split].setdefault('_rows', []).append(
                        (expanded, np.full(len(chosen), run), chosen.astype(np.int32)))
        for context in contexts:
            dest, result = results[context]
            for split in SPLITS:
                rows = result['splits'][split].pop('_rows', [])
                if not rows:
                    continue
                values = np.concatenate([row[0] for row in rows])
                ids = np.concatenate([row[1] for row in rows])
                starts = np.concatenate([row[2] for row in rows])
                name = f'dataset-{split}/{group}.npz'
                atomic_npz(dest / name, sequences=values,
                           context_tokens=values[:, :context],
                           prediction_tokens=values[:, context:],
                           feature_names=features, run_ids=ids,
                           token_starts=starts,
                           truncated=np.zeros(len(values), dtype=bool))
                entry = result['splits'][split]
                entry['windows'] += len(values)
                entry['shards'].append(dict(path=name, windows=len(values),
                                            runs=list(dict.fromkeys(ids.tolist()))))
        print(f'completed shard group {group} of {len(groups)}', flush=True)
    for context, (dest, result) in results.items():
        for split in SPLITS:
            result['splits'][split]['runs'] = sorted({run for shard in
                result['splits'][split]['shards'] for run in shard['runs']})
        for filename in ('dataset-boundaries.json',):
            (dest / filename).write_bytes((source / filename).read_bytes())
        atomic_json(dest / 'dataset-index.json', result)
        atomic_json(dest / 'post-complete.json', dict(
            runs=len(set().union(*(set(result['splits'][s]['runs']) for s in SPLITS))),
            context=context, prediction=future,
            sourceDataset=str(source),
            trainWindows=result['splits']['train']['windows'],
            validationWindows=result['splits']['validation']['windows'],
            testWindows=result['splits']['test']['windows']))
        print(dest, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--contexts', nargs='+', type=int, default=[20, 50])
    args = parser.parse_args()
    build(args.source, args.output, args.contexts)


if __name__ == '__main__':
    main()
