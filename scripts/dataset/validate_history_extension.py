#!/usr/bin/env python3
"""Check a staged 20+10 or 50+10 dataset against its 10+10 source."""
import argparse
import hashlib
import json
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset', required=True, type=Path)
    parser.add_argument('--source', required=True, type=Path)
    parser.add_argument('--context', required=True, type=int)
    parser.add_argument('--features', required=True, type=Path)
    args = parser.parse_args()
    dataset = args.dataset
    index_bytes = (dataset/'dataset-index.json').read_bytes()
    index = json.loads(index_bytes)
    original = json.loads((args.source/'dataset-index.json').read_text())
    completed = json.loads((dataset/'post-complete.json').read_text())
    stats = json.loads((dataset/'training-input-stats.json').read_text())
    selected = json.loads(args.features.read_text())['selectedFeatures']
    if index['context'] != args.context or index['future'] != 10:
        raise ValueError('wrong context or future length')
    if index['splitUnit'] != 'sample' or index['feature_names'] != original['feature_names']:
        raise ValueError('split or feature schema differs from 10+10 source')
    if index.get('historyExtension', {}).get('sourceContext') != 10:
        raise ValueError('missing 10+10 source provenance')
    for split in ('train', 'validation', 'test'):
        current = index['splits'][split]
        prior = original['splits'][split]
        if set(current['runs']) != set(prior['runs']) or len(current['runs']) != 1505:
            raise ValueError(f'{split} does not retain all 1,505 runs')
        if current['windows'] > prior['windows'] or current['windows'] <= 0:
            raise ValueError(f'{split} has invalid window count')
        if completed[split+'Windows'] != current['windows']:
            raise ValueError(f'{split} completion count differs from index')
    signature = stats['signature']
    if signature['context'] != args.context:
        raise ValueError('input statistics context mismatch')
    if signature['indexSha256'] != hashlib.sha256(index_bytes).hexdigest():
        raise ValueError('input statistics index hash mismatch')
    if signature['boundariesSha256'] != hashlib.sha256(
            (dataset/'dataset-boundaries.json').read_bytes()).hexdigest():
        raise ValueError('input statistics boundaries hash mismatch')
    if set(signature['bucketFeatures']) != set(selected):
        raise ValueError('input statistics target set differs from 10+10 study')
    if signature['directFeatures'] != ['base_rtt', 'is_udp']:
        raise ValueError('direct inputs differ from the 10+10 Transformer')
    for split in ('train', 'validation', 'test'):
        for shard in index['splits'][split]['shards']:
            if not (dataset/shard['path']).is_file():
                raise ValueError(f'missing shard: {shard["path"]}')
    print(json.dumps({split: index['splits'][split]['windows']
                      for split in ('train', 'validation', 'test')}))


if __name__ == '__main__':
    main()
