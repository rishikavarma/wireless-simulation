"""Bounded-memory dataset shards and split metadata for large collections."""
import json
import os
import shutil
import zipfile
import csv
import gzip
import concurrent.futures as cf
import time

import numpy as np

from dataset_presets import is_test_run, rng_of, split_rng_runs, test_replicates
from stream_parts import planned_parts
from run_completion import sealed_parts


def atomic_json(path, value):
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(value, indent=2) + '\n')
    os.replace(temporary, path)


def atomic_npz(path, **arrays):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    with temporary.open('wb') as handle:
        np.savez_compressed(handle, **arrays)
    os.replace(temporary, path)


def archive_run_tokens(features_path, destination, run_id, source_names, edges):
    """Keep every RTT token from one run before the raw simulation files are discarded."""
    from tokenize_sequences import build_matrix, continuous_feature_names, read_commented_csv

    fields, rows = read_commented_csv(features_path)
    names = continuous_feature_names(fields)
    if names != source_names or not rows:
        raise ValueError('missing tokens or feature schema mismatch for '+run_id)
    continuous, _ = build_matrix(rows, names, mode='values')
    tokens, columns = vector_tokenize(continuous[np.newaxis, :, :], names, edges)
    timing_names = ('t_start_s', 't_end_s', 'window_s', 'n_samples')
    timing = np.array([[float(row[key]) for key in timing_names] for row in rows],
                      dtype=np.float64)
    atomic_npz(destination, tokens=tokens[0], continuous=continuous,
               timing=timing, timing_names=np.asarray(timing_names),
               feature_names=np.asarray(columns), source_feature_names=np.asarray(names),
               run_id=np.asarray(run_id))
    return len(rows)


def _archive_token_task(task):
    return archive_run_tokens(*task)


def window_token_runs(paths, seq_len, stride, expected_columns, expected_run_ids=None):
    """Cut configurable datapoints from complete per-run token lists."""
    if expected_run_ids is not None and len(paths) != len(expected_run_ids):
        raise ValueError('token archive and expected run counts differ')
    sequences, run_ids, starts = [], [], []
    for position, path in enumerate(paths):
        with np.load(path) as archive:
            tokens = archive['tokens']
            columns = [str(name) for name in archive['feature_names']]
            run_id = str(archive['run_id'])
        if expected_run_ids is not None and run_id != expected_run_ids[position]:
            raise ValueError(f'token archive run ID mismatch in {path}: {run_id}')
        if columns != expected_columns:
            raise ValueError('token archive schema mismatch in '+str(path))
        if tokens.shape[0] < seq_len:
            raise ValueError(f'{run_id} has {tokens.shape[0]} tokens; need {seq_len}')
        for start in range(0, tokens.shape[0] - seq_len + 1, stride):
            sequences.append(tokens[start:start + seq_len])
            run_ids.append(run_id)
            starts.append(start)
    return np.stack(sequences), np.asarray(run_ids), np.asarray(starts, dtype=np.int32)


def stream_campaign(root, out, manifest, batch_runs, calibration_runs,
                    run_batch, prepare_features, part_start=None, part_stop=None,
                    finalize_only=False, max_hours=None, include_calibration=True,
                    post_jobs=8):
    """Run, tokenize and discard each part; assign saved parts to splits at the end."""
    from make_datasets import load_run_windows, fit_boundaries_on_train
    from analyze_dataset import RADIO_FEATURES, summarize

    runs = manifest['runs']
    record_start, record_end = map(int, manifest.get('recordWindowS', [20, 119]))
    radio_bins = record_end-record_start
    train_rng, test_rng = split_rng_runs(manifest)
    held_out = test_replicates(manifest)
    parts, chosen = planned_parts(manifest, batch_runs, calibration_runs)
    parts = sealed_parts(out, parts)
    # If all parts are sealed but no training run survived, preserve raw archives
    # and report the outcome without inventing calibration or a training dataset.
    if (all((out/'sealed-parts'/f'{i:05d}.json').exists() for i in range(len(parts)))
            and not any(not is_test_run(rec, test_rng) for group in parts for rec in group)):
        retained = {rec['prefix'] for group in parts for rec in group}
        atomic_json(out/'completion-summary.json', dict(partial=True,
            plannedRuns=len(runs), completedRuns=len(retained),
            completedRunIds=[rec['prefix'] for rec in runs if rec['prefix'] in retained],
            omittedRunIds=[rec['prefix'] for rec in runs if rec['prefix'] not in retained],
            policy='completed raw runs retained; no training calibration survived'))
        atomic_json(out/'default-dataset.json', dict(status='raw-only-no-training-calibration',
            partial=True, completion='completion-summary.json'))
        return
    count = len(chosen)
    calibration_ids = {r['prefix'] for r in chosen}

    progress_path = out/'stream-progress.json'
    expected = dict(format='stream-parts-v1', batchRuns=batch_runs,
                    calibrationRuns=count, calibrationIds=[r['prefix'] for r in chosen],
                    parts=[])
    progress = json.loads(progress_path.read_text()) if progress_path.exists() else expected
    progress.setdefault('tokenRuns', {})
    progress.setdefault('emptyParts', [])
    if 'sourceFeatureNames' in progress:
        validate_token_schema(progress['sourceFeatureNames'], manifest['settings']['tokenMode'])
    for key in ('format', 'batchRuns', 'calibrationRuns', 'calibrationIds'):
        if progress[key] != expected[key]:
            raise ValueError('stream settings changed; resume with the original batch and calibration sizes')
    completed = progress['parts']
    numbers = [p['number'] for p in completed]
    if len(numbers) != len(set(numbers)) or numbers != sorted(numbers):
        raise ValueError('stream progress has duplicate or unordered part numbers')
    if len(completed) > len(parts):
        raise ValueError('stream progress exceeds the planned run count')
    completed_by_number = {p['number']: p for p in completed}
    for number, group in enumerate(parts):
        if number in completed_by_number and completed_by_number[number]['runs'] != [r['prefix'] for r in group]:
            raise ValueError('saved stream parts disagree with the manifest')
    if part_start is not None:
        if not (0 <= part_start < part_stop <= len(parts)):
            raise ValueError(f'part range must satisfy 0 <= start < stop <= {len(parts)}')
        # A distributed tokenizer receives the collector's fitted boundaries.
        # It does not need to reprocess calibration part zero for every part.
        selected_numbers = set(range(part_start, part_stop))
        if include_calibration and not (out/'dataset-boundaries.json').exists():
            selected_numbers.add(0)
    else:
        selected_numbers = set(range(len(parts)))
    if finalize_only:
        selected_numbers = set()
    print(f'stream plan: {len(parts)} parts; selected {len(selected_numbers)}', flush=True)

    def raw_path(rec):
        prefix = rec['prefix']
        if prefix in ('', '.', '..') or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.' for c in prefix):
            raise ValueError('unsafe raw output prefix: '+repr(prefix))
        return root/'results'/prefix

    def discard(group):
        for rec in group:
            path = raw_path(rec)
            if path.is_symlink():
                raise ValueError('refusing to remove a symlinked raw output: '+str(path))
            if path.exists():
                shutil.rmtree(path)

    def token_path(rec):
        return out/'token-runs'/(rec['prefix']+'.npz')

    def saved_part_path(number, group):
        temporary = out/'dataset-parts'/f'{number:05d}.npz'
        if temporary.exists():
            return temporary
        index_path = out/'dataset-index.json'
        if index_path.exists():
            index = json.loads(index_path.read_text())
            for split in index['splits'].values():
                for shard in split['shards']:
                    if shard['runs'] == [rec['prefix'] for rec in group]:
                        return out/shard['path']
        raise ValueError('saved window shard missing for part '+str(number))

    def save_token_lists(group, names, edges):
        def task(rec):
            target = token_path(rec)
            if target.exists():
                with np.load(target) as saved:
                    count = len(saved['tokens'])
                    if [str(x) for x in saved['source_feature_names']] != names:
                        raise ValueError('saved token schema changed for '+rec['prefix'])
                    if str(saved['run_id']) != rec['prefix']:
                        raise ValueError('saved token archive belongs to another run: '+rec['prefix'])
            else:
                source = raw_path(rec)/(rec['prefix']+'-features.csv')
                return source, target, rec['prefix'], names, edges
            return None

        tasks = [task(rec) for rec in group]
        missing = [item for item in tasks if item is not None]
        counts = {}
        if missing:
            with cf.ProcessPoolExecutor(max_workers=min(post_jobs, len(missing))) as pool:
                for item, count in zip(missing, pool.map(_archive_token_task, missing)):
                    counts[item[2]] = count
        for rec in group:
            count = counts.get(rec['prefix'])
            if count is None:
                with np.load(token_path(rec)) as saved:
                    count = len(saved['tokens'])
            progress['tokenRuns'][rec['prefix']] = dict(
                path=str(token_path(rec).relative_to(out)), tokens=count, complete=True)

    def prepare_group(group):
        # Each run writes to its own directory; concurrent folding avoids a
        # long serial postprocessing phase after parallel simulations.
        with cf.ThreadPoolExecutor(max_workers=min(post_jobs, len(group))) as pool:
            list(pool.map(prepare_features, group))

    # A collector has a binary; a merge-only coordinator may have only archives.
    if not finalize_only:
        run_batch([], True)
    deadline = time.monotonic() + max_hours * 3600 if max_hours else None
    for number, group in enumerate(parts):
        if number not in selected_numbers:
            continue
        if deadline is not None and number != 0 and time.monotonic() >= deadline:
            print('time budget reached; remaining selected parts can be resumed', flush=True)
            break
        if number in completed_by_number:
            missing = [rec for rec in group if not token_path(rec).exists()]
            if missing:
                # Older stream parts kept only fixed 20-token windows. Re-run
                # their original configs to recover complete token histories.
                run_batch(missing, False)
                prepare_group(missing)
                edges = json.loads((out/'dataset-boundaries.json').read_text())
                names = progress['sourceFeatureNames']
                save_token_lists(group, names, edges)
                columns = progress['featureNames']
                rebuilt, ids, _ = window_token_runs(
                    [token_path(rec) for rec in group], 20,
                    manifest['settings']['windowStride'], columns,
                    [rec['prefix'] for rec in group])
                with np.load(saved_part_path(number, group)) as saved:
                    if (rebuilt.shape != saved['sequences'].shape or
                            not np.array_equal(rebuilt, saved['sequences'], equal_nan=True) or
                            not np.array_equal(ids, saved['run_ids'])):
                        raise ValueError('recovered tokens differ from saved windows in part '
                                         +str(number))
                atomic_json(progress_path, progress)
            discard(group)
            continue
        if not group:
            if number not in progress['emptyParts']:
                progress['emptyParts'].append(number)
                progress['emptyParts'].sort()
                atomic_json(progress_path, progress)
            continue
        part_started = time.monotonic()
        outcomes = run_batch(group, False)
        if any(r['exit'] not in (0, 1) for r in outcomes):
            raise ValueError('simulation crash in part '+str(number))
        prepare_group(group)
        paths = [raw_path(r)/(r['prefix']+'-features.csv') for r in group]
        if not (out/'dataset-boundaries.json').exists():
            if any(is_test_run(rec, test_rng) for rec in group):
                # A later training part may provide calibration; revisit this part
                # after all archives arrive rather than fitting on held-out data.
                continue
            sample, names, ids, _ = load_run_windows(paths, seq_len=1, stride=1)
            validate_token_schema(names, manifest['settings']['tokenMode'])
            if set(ids) != {rec['prefix'] for rec in group}:
                raise ValueError('calibration run has no feature tokens')
            edges = fit_boundaries_on_train(sample, names, 50)
            progress['usedCalibrationIds'] = [rec['prefix'] for rec in group]
            progress['calibrationTokens'] = len(sample)
            progress['sourceFeatureNames'] = names
            progress['featureNames'] = [
                name if name == 'is_udp' else name+'_bucket' for name in names]
            atomic_json(out/'dataset-boundaries.json', edges)
            del sample
        else:
            edges = json.loads((out/'dataset-boundaries.json').read_text())
        names = progress['sourceFeatureNames']
        save_token_lists(group, names, edges)
        columns = progress['featureNames']
        tokens, ids, starts = window_token_runs(
            [token_path(rec) for rec in group], 20,
            manifest['settings']['windowStride'], columns,
            [rec['prefix'] for rec in group])
        if set(ids) != {r['prefix'] for r in group}:
            raise ValueError('a completed run has no training windows')
        target = out/'dataset-parts'/f'{number:05d}.npz'
        atomic_npz(target, sequences=tokens, feature_names=np.asarray(columns),
                   source_feature_names=np.asarray(names), run_ids=np.asarray(ids),
                   token_starts=starts,
                   truncated=np.zeros(len(ids), dtype=bool))
        del tokens
        with cf.ProcessPoolExecutor(max_workers=min(post_jobs, len(outcomes))) as pool:
            radios = [radio for _, _, radio in pool.map(summarize, outcomes)]
        atomic_npz(out/'radio-parts'/f'{number:05d}.npz', values=np.stack(radios),
                   run_ids=np.asarray([r['prefix'] for r in group]),
                   feature_names=np.asarray(RADIO_FEATURES),
                   start_s=np.arange(record_start,record_end), end_s=np.arange(record_start+1,record_end+1))
        with np.load(target) as saved:
            if saved['sequences'].shape != (len(ids), 20, len(names)) or set(saved['run_ids']) != set(ids):
                raise ValueError('token archive failed verification for part '+str(number))
        with np.load(out/'radio-parts'/f'{number:05d}.npz') as saved:
            if saved['values'].shape != (len(group), radio_bins, len(RADIO_FEATURES)) or set(saved['run_ids']) != set(r['prefix'] for r in group):
                raise ValueError('radio archive failed verification for part '+str(number))
        if manifest['settings'].get('tcpOnly'):
            measurement_dir = out/'tcp-measurements'
            rtt_dir = out/'rtt-samples'
            measurement_dir.mkdir(exist_ok=True)
            rtt_dir.mkdir(exist_ok=True)
            measurement_columns = ('time_s', 'base_rtt', 'rtt_update_count',
                                   'cwnd_bytes', 'sent_bytes', 'acked_bytes', 'lost_bytes')
            for rec in group:
                prefix = rec['prefix']
                source = raw_path(rec)/(prefix+'-tcp.csv')
                target = measurement_dir/(prefix+'.csv.gz')
                temporary = target.with_suffix('.tmp')
                with source.open(newline='') as inp, gzip.open(temporary, 'wt', newline='') as dest:
                    reader = csv.DictReader(row for row in inp if not row.startswith('#'))
                    if not set(measurement_columns).issubset(reader.fieldnames or ()):
                        raise ValueError('TCP measurement fields missing for '+prefix)
                    writer = csv.DictWriter(dest, fieldnames=measurement_columns)
                    writer.writeheader()
                    writer.writerows({key: row[key] for key in measurement_columns} for row in reader)
                os.replace(temporary, target)
                rtt_source = raw_path(rec)/(prefix+'-rtt-samples.csv')
                rtt_target = rtt_dir/(prefix+'.csv.gz')
                rtt_temporary = rtt_target.with_suffix('.tmp')
                with rtt_source.open('rb') as inp, gzip.open(rtt_temporary, 'wb') as dest:
                    shutil.copyfileobj(inp, dest)
                os.replace(rtt_temporary, rtt_target)
        part_record = dict(number=number, runs=[r['prefix'] for r in group],
                              replicate=group[0]['replicate'], rngRun=rng_of(group[0]),
                              windows=len(ids), wallS=round(time.monotonic()-part_started, 2))
        completed.append(part_record)
        completed.sort(key=lambda part: part['number'])
        completed_by_number[number] = part_record
        atomic_json(progress_path, progress)
        discard(group)
        print('stream part', number+1, '/', len(parts), 'saved and raw files removed', flush=True)

    if sorted([part['number'] for part in completed] + progress['emptyParts']) != list(range(len(parts))):
        print(f'saved {len(completed)}/{len(parts)} parts; collect remaining parts before finalization', flush=True)
        return

    retained_ids = {prefix for part in completed for prefix in part['runs']}
    planned_runs = runs
    runs = [rec for rec in runs if rec['prefix'] in retained_ids]
    completion = dict(partial=len(runs) != len(planned_runs),
                      plannedRuns=len(planned_runs), completedRuns=len(runs),
                      completedRunIds=[rec['prefix'] for rec in runs],
                      omittedRunIds=[rec['prefix'] for rec in planned_runs if rec['prefix'] not in retained_ids],
                      policy='retain completed whole runs only; exclude interrupted trajectories')
    atomic_json(out/'completion-summary.json', completion)
    if not runs:
        atomic_json(out/'default-dataset.json', dict(status='no-completed-runs',
                    completion='completion-summary.json', partial=True))
        return

    index = dict(format='sharded-npz-v1', context=10, future=10,
                 tokenization=dict(mode=manifest['settings']['tokenMode']),
                 splitUnit='matched RNG run', testReplicates=sorted(held_out),
                 testRngRuns=sorted(test_rng), trainRngRuns=sorted(train_rng),
                 windowStride=manifest['settings']['windowStride'],
                 source_feature_names=progress['sourceFeatureNames'],
                 feature_names=progress['featureNames'],
                 quantileFit=dict(method='stratified calibration runs from training replicate',
                                  runIds=progress.get('usedCalibrationIds', progress['calibrationIds']),
                                  seenTrainTokens=progress['calibrationTokens']), splits={})
    radio_index = dict(format='sharded-radio-npz-v1', feature_names=RADIO_FEATURES, splits={})
    for split, is_test in [('train', False), ('test', True)]:
        selected = [p for p in completed
                    if (part_rng(p, runs) in test_rng) == is_test]
        entry = dict(runs=[r for p in selected for r in p['runs']],
                     windows=sum(p['windows'] for p in selected), shards=[])
        radio_index['splits'][split] = []
        for ordinal, part in enumerate(selected):
            number = part['number']
            filename = f'dataset-{split}/{ordinal:05d}.npz'
            destination = out/filename
            destination.parent.mkdir(exist_ok=True)
            source = out/'dataset-parts'/f'{number:05d}.npz'
            if source.exists():
                os.replace(source, destination)
            elif not destination.exists():
                raise ValueError('missing token archive for part '+str(number))
            entry['shards'].append(dict(path=filename, windows=part['windows'], runs=part['runs']))
            radio_file = f'radio-{split}/{ordinal:05d}.npz'
            radio_destination = out/radio_file
            radio_destination.parent.mkdir(exist_ok=True)
            radio_source = out/'radio-parts'/f'{number:05d}.npz'
            if radio_source.exists():
                os.replace(radio_source, radio_destination)
            elif not radio_destination.exists():
                raise ValueError('missing radio archive for part '+str(number))
            radio_index['splits'][split].append(dict(path=radio_file, runs=part['runs']))
        index['splits'][split] = entry
    index['partial'] = completion['partial']
    index['completion'] = 'completion-summary.json'
    atomic_json(out/'dataset-index.json', index)
    atomic_json(out/'token-runs-index.json', dict(
        format='per-run-rtt-tokens-v1', features=progress['featureNames'],
        sourceFeatures=progress['sourceFeatureNames'],
        timingColumns=['t_start_s', 't_end_s', 'window_s', 'n_samples'],
        runs=progress['tokenRuns']))
    atomic_json(out/'radio-index.json', radio_index)
    if manifest['settings'].get('tcpOnly'):
        atomic_json(out/'tcp-measurements-index.json', dict(
            format='tcp-measurements-csv-gz-v1',
            columns=['time_s', 'base_rtt', 'rtt_update_count',
                     'cwnd_bytes', 'sent_bytes', 'acked_bytes', 'lost_bytes'],
            runs={r['prefix']:dict(measurements='tcp-measurements/'+r['prefix']+'.csv.gz',
                                   rttSamples='rtt-samples/'+r['prefix']+'.csv.gz') for r in runs}))
    for directory in (out/'dataset-parts', out/'radio-parts'):
        if directory.exists():
            directory.rmdir()
    outcomes = [json.loads((out/'logs'/(r['prefix']+'.json')).read_text()) for r in runs]
    atomic_json(out/'run-outcomes.json', dict(runs=outcomes))
    atomic_json(out/'dataset-outcomes.json', dict(
        policy='retain all completed network outcomes; missing observations remain missing',
        runs={r['prefix']:dict(exit=r['exit'], applicationPassed=r['exit']==0,
                               case=r['case'], group=r['group'], replicate=r['replicate'])
              for r in outcomes}))
    atomic_json(out/'post-complete.json', dict(runs=len(runs), format=index['format'],
        trainWindows=index['splits']['train']['windows'],
        testWindows=index['splits']['test']['windows']))
    # Preserve the streamed RNG split for seed-generalization diagnostics, but
    # expose a stratified train/validation/test dataset as the default artifact.
    if len({rec['case'] for rec in runs}) < 1:
        atomic_json(out/'default-dataset.json', dict(index='dataset-index.json',
                    splitUnit='matched RNG run', partial=completion['partial'],
                    completion='completion-summary.json'))
        return
    # Cloud workers build the default stratified shards after the collector has
    # sealed the immutable token and radio indexes.
    if os.environ.get('DISTRIBUTED_POSTPROCESS') == '1':
        return
    from materialize_windows import materialize_by_sample
    settings = manifest['settings']
    profile_out = out/'windows-random-c10-p10-step1-10'
    profile_index = profile_out/'dataset-index.json'
    if (profile_index.exists() and (profile_out/'post-complete.json').exists() and
            (profile_out/'radio-index.json').exists()):
        saved = json.loads(profile_index.read_text())
        if (saved.get('splitUnit') != 'sample' or saved.get('context') != 10 or
                saved.get('future') != 10 or saved.get('windowStepRange') != [1, 10] or
                saved.get('splitSeed') != settings.get('designSeed', 0) or
                saved.get('testFraction') != settings.get('testFraction', 0.2) or
                saved.get('validationFraction') != settings.get('validationFraction', 0.1) or
                saved.get('sourceDataset') != str(out.resolve())):
            raise ValueError('saved default sample dataset uses different settings')
        dataset_metadata(profile_out)
    else:
        materialize_by_sample(out, profile_out, 10, 10)
    atomic_json(out/'default-dataset.json', dict(
        path='windows-random-c10-p10-step1-10',
        index='windows-random-c10-p10-step1-10/dataset-index.json',
        splitUnit='sample', partial=completion['partial'],
        completion='completion-summary.json'))
    print('streamed', len(runs), 'runs into sample-level train/validation/test shards', flush=True)


def part_rng(part, runs):
    """Verify a saved part against the manifest before assigning its split."""
    by_prefix = {rec['prefix']: rec for rec in runs}
    if any(prefix not in by_prefix for prefix in part['runs']):
        raise ValueError('saved stream part has an unknown run')
    matches = {rng_of(by_prefix[prefix]) for prefix in part['runs']}
    if len(matches) != 1:
        raise ValueError('saved stream part has no single RNG run')
    rng_run = matches.pop()
    if 'rngRun' in part and part['rngRun'] != rng_run:
        raise ValueError('saved stream part RNG run disagrees with the manifest')
    return rng_run


def batches(items, size):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def vector_tokenize(values, names, edges):
    """Apply the existing right-sided bucket convention while keeping missing values."""
    tokens = np.empty_like(values)
    columns = []
    for j, name in enumerate(names):
        plane = values[:, :, j]
        direct = name == 'is_udp'
        columns.append(name if direct else name + '_bucket')
        tokens[:, :, j] = plane if direct else np.searchsorted(edges[name], plane, side='right')
        tokens[:, :, j][np.isnan(plane)] = np.nan
    return tokens, columns


def validate_token_schema(names, mode):
    """Reject archived tokens whose RTT features do not match their token mode."""
    if 'minrtt' in names or 'min_rtt' in names:
        raise ValueError('minrtt is retired; regenerate the token dataset')
    if mode == 'rtt' and 'base_rtt' in names:
        raise ValueError('RTT tokens must omit base_rtt; regenerate the token dataset')
    if mode == 'fixed' and 'base_rtt' not in names:
        raise ValueError('fixed tokens must contain base_rtt; regenerate the token dataset')


def post_sharded(root, out, manifest):
    from make_datasets import load_run_windows, fit_boundaries_on_train
    config = manifest['settings']
    train_rng, test_rng = split_rng_runs(manifest)
    held_out = test_replicates(manifest)
    groups = {split: [r for r in manifest['runs'] if is_test_run(r, test_rng) == is_test]
              for split, is_test in [('train', False), ('test', True)]}
    paths = lambda group: [root/'results'/r['prefix']/(r['prefix']+'-features.csv') for r in group]
    rng = np.random.default_rng(config['designSeed'])
    sample_values = sample_keys = None
    sample_limit = config['quantileSampleTokens']
    seen = 0
    names = None
    for group in batches(groups['train'], config['shardRuns']):
        values, schema, _, _ = load_run_windows(paths(group), seq_len=1, stride=1)
        validate_token_schema(schema, config['tokenMode'])
        if names is not None and names != schema:
            raise ValueError('feature schema changed between training batches')
        names = schema
        keys = rng.random(len(values))
        seen += len(values)
        if sample_values is not None:
            values = np.concatenate((sample_values, values))
            keys = np.concatenate((sample_keys, keys))
        # The smallest independent random priorities are a uniform sample of all
        # training tokens seen so far. No held-out data enters boundary fitting.
        keep = np.argpartition(keys, sample_limit-1)[:sample_limit] if len(keys) > sample_limit else np.arange(len(keys))
        sample_values, sample_keys = values[keep], keys[keep]
    edges = fit_boundaries_on_train(sample_values, names, 50)
    del sample_values, sample_keys
    (out/'dataset-boundaries.json').write_text(json.dumps(edges, indent=2)+'\n')
    index = dict(format='sharded-npz-v1', context=10, future=10,
        tokenization=dict(mode=config['tokenMode']),
        splitUnit='matched RNG run', testReplicates=sorted(held_out),
        testRngRuns=sorted(test_rng), trainRngRuns=sorted(train_rng),
        windowStride=config['windowStride'], source_feature_names=names,
        quantileFit=dict(method='uniform random-priority sample of training tokens',
                         sampleTokens=min(sample_limit, seen), seenTrainTokens=seen,
                         seed=config['designSeed']), splits={})
    for split, runs in groups.items():
        entry = dict(runs=[r['prefix'] for r in runs], windows=0, shards=[])
        for number, group in enumerate(batches(runs, config['shardRuns'])):
            values, schema, ids, _ = load_run_windows(paths(group), seq_len=20, stride=config['windowStride'])
            if schema != names:
                raise ValueError('train/test feature schemas differ')
            if set(ids) != {r['prefix'] for r in group}:
                raise ValueError('a run has no complete training window')
            tokens, columns = vector_tokenize(values, names, edges)
            index['feature_names'] = columns
            filename = f'dataset-{split}/{number:05d}.npz'
            target = out/filename
            target.parent.mkdir(exist_ok=True)
            np.savez_compressed(target, sequences=tokens, feature_names=np.array(columns),
                source_feature_names=np.array(names), run_ids=np.array(ids),
                truncated=np.zeros(len(ids), dtype=bool))
            entry['windows'] += len(tokens)
            entry['shards'].append(dict(path=filename, windows=len(tokens), runs=[r['prefix'] for r in group]))
        index['splits'][split] = entry
    (out/'dataset-index.json').write_text(json.dumps(index, indent=2)+'\n')
    (out/'post-complete.json').write_text(json.dumps(dict(runs=len(manifest['runs']),
        format=index['format'], trainWindows=index['splits']['train']['windows'],
        testWindows=index['splits']['test']['windows']), indent=2)+'\n')
    print('postprocessed', len(manifest['runs']), 'runs into indexed shards', flush=True)


def dataset_metadata(out):
    """Validate split identities and array headers without loading all sequence data."""
    index_path = out/'dataset-index.json'
    if not index_path.exists():
        result = {}
        for split in ('train', 'test'):
            with np.load(out/f'dataset-{split}.npz') as data:
                result[split] = dict(runs=set(data['run_ids']), windows=len(data['sequences']),
                                     features=len(data['feature_names']))
        return result
    index = json.loads(index_path.read_text())
    seq_len = index['context'] + index['future']
    result = {}
    for split, entry in index['splits'].items():
        seen = set()
        count = 0
        for shard in entry['shards']:
            path = out/shard['path']
            with zipfile.ZipFile(path) as archive, archive.open('sequences.npy') as array:
                version = np.lib.format.read_magic(array)
                reader = np.lib.format.read_array_header_1_0 if version == (1, 0) else np.lib.format.read_array_header_2_0
                shape, _, _ = reader(array)
            assert shape == (shard['windows'], seq_len, len(index['feature_names'])), str(path)
            with np.load(path) as data:
                ids = set(data['run_ids'])
                assert ids == set(shard['runs']) and not seen & ids, str(path)
                assert list(data['feature_names']) == index['feature_names'], str(path)
            seen.update(ids)
            count += shape[0]
        assert seen == set(entry['runs']) and count == entry['windows'], split
        result[split] = dict(runs=seen, windows=count, features=len(index['feature_names']))
    return result


class RadioWriter:
    """Write the existing radio tensor as one archive per split or bounded shards."""
    def __init__(self, out, manifest, features):
        self.out, self.features = out, features
        self.record_start, self.record_end = map(int, manifest.get('recordWindowS', [20, 119]))
        self.limit = manifest.get('settings', {}).get('shardRuns', 0)
        self.by_prefix = {rec['prefix']: rec for rec in manifest['runs']}
        _, self.test_rng = split_rng_runs(manifest)
        self.buffers = {split: [] for split in ('train', 'test')}
        self.index = {split: [] for split in self.buffers}

    def add(self, rec, values):
        split = 'test' if is_test_run(self.by_prefix[rec['prefix']], self.test_rng) else 'train'
        self.buffers[split].append((rec['prefix'], values))
        if self.limit and len(self.buffers[split]) >= self.limit:
            self.flush(split)

    def flush(self, split):
        pending = self.buffers[split]
        if not pending:
            return
        filename = f'radio-{split}/{len(self.index[split]):05d}.npz' if self.limit else f'radio-{split}.npz'
        path = self.out/filename
        path.parent.mkdir(exist_ok=True)
        np.savez_compressed(path, values=np.stack([v for _, v in pending]),
            run_ids=np.array([p for p, _ in pending]), feature_names=np.array(self.features),
            start_s=np.arange(self.record_start,self.record_end),
            end_s=np.arange(self.record_start+1,self.record_end+1))
        self.index[split].append(dict(path=filename, runs=[p for p, _ in pending]))
        self.buffers[split] = []

    def close(self):
        for split in self.buffers:
            self.flush(split)
        if self.limit:
            (self.out/'radio-index.json').write_text(json.dumps(dict(
                format='sharded-radio-npz-v1', feature_names=self.features, splits=self.index), indent=2)+'\n')
