#!/usr/bin/env python3
"""Project finalized per-run tokens and window shards onto UE-observable metrics.

The token times, run IDs, window starts, splits, and fitted bucket boundaries
are inherited unchanged. gNB/server observations and mixed-origin KPI summaries
are excluded. This is a projection of saved tokens, so no simulation is rerun.
"""
from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

import numpy as np

from dataset_storage import atomic_json, atomic_npz


UE_PREFIXES = (
    'tb_dl_rx_', 'tb_ul_tx_', 'harq_dl_', 'bsr_ul_',
    'event_dl_pdcp_rx_', 'event_dl_rlc_am_rx_', 'event_dl_ntn_boundary_',
    'event_ul_pdcp_tx_', 'event_ul_rlc_am_tx_', 'event_ul_rlc_tx_drop_',
    'event_ue_ctrl_tx_', 'event_ue_ctrl_rx_',
)
UE_EVENTS = {
    'event_randomaccesssuccessful_count', 'event_randomaccesserror_count',
    'event_connectionestablished_count', 'event_connectionreconfiguration_count',
    'event_handoverendok_count', 'event_handoverenderror_count',
    'event_radiolinkfailure_count', 'event_crnti_msg3_count',
}
DIRECT_WORKLOADS = {'voip', 'iperf', 'cbr', 'onoff'}


def ue_features(names: list[str]) -> list[str]:
    """Keep UE TCP/application, UE PHY/MAC/RLC/PDCP, and UE RRC features."""
    if 'is_udp' not in names:
        raise ValueError('transport marker missing from token schema')
    ue_socket_end = names.index('is_udp')
    selected = []
    for position, name in enumerate(names):
        if (position <= ue_socket_end or name == 'sinr_dl_db' or
                name in UE_EVENTS or name.startswith(UE_PREFIXES)):
            selected.append(name)
    if len(set(selected)) != len(selected) or not selected or 'is_udp' not in selected:
        raise ValueError('unexpected UE feature schema')
    return selected


def project_shards(source: Path, output: Path, index: dict, positions: list[int],
                   columns: list[str], server_runs: set[str], socket_columns: int) -> dict:
    updated = dict(index)
    updated['feature_names'] = columns
    updated['source_feature_names'] = [n.removesuffix('_bucket') for n in columns]
    if 'sourceDataset' in updated:
        updated['sourceDataset'] = str((output.parent if source.name.startswith('windows-')
                                        else output).resolve())
    for split in index['splits'].values():
        for shard in split['shards']:
            relative = shard['path']
            with np.load(source / relative, allow_pickle=False) as saved:
                if list(saved['feature_names']) != index['feature_names']:
                    raise ValueError(f'feature schema mismatch in {source / relative}')
                sequences = saved['sequences'][..., positions]
                if server_runs:
                    server_rows = np.isin(saved['run_ids'], list(server_runs))
                    sequences[server_rows, :, :socket_columns] = np.nan
                arrays = {name: saved[name] for name in saved.files
                          if name not in ('sequences', 'context_tokens',
                                          'prediction_tokens', 'feature_names')}
            atomic_npz(output / relative, sequences=sequences,
                       context_tokens=sequences[:, :index['context']],
                       prediction_tokens=sequences[:, index['context']:],
                       feature_names=np.asarray(columns), **arrays)
    return updated


def make(source: Path, output: Path) -> None:
    source, output = source.resolve(), output.resolve()
    if output == source or output.is_relative_to(source) or source.is_relative_to(output):
        raise ValueError('source and output must be separate directories')
    if not (source / 'post-complete.json').is_file():
        raise ValueError('source campaign is not finalized')
    token_index = json.loads((source / 'token-runs-index.json').read_text())
    names = token_index['sourceFeatures']
    selected = ue_features(names)
    manifest = json.loads((source / 'manifest.json').read_text())
    server_runs = {run['prefix'] for run in manifest['runs']
                   if run['knobs'].get('direction') == 'dl'
                   and run['knobs'].get('workload') in DIRECT_WORKLOADS}
    if not set(token_index['runs']).issubset({run['prefix'] for run in manifest['runs']}):
        raise ValueError('token archive contains an unknown manifest run')
    server_runs.intersection_update(token_index['runs'])
    socket_columns = selected.index('is_udp')
    positions = [names.index(name) for name in selected]
    columns = [name if name == 'is_udp' else name + '_bucket' for name in selected]
    if [token_index['features'][i] for i in positions] != columns:
        raise ValueError('token archive bucket columns do not match source features')
    output.mkdir(parents=True, exist_ok=True)
    for run, entry in token_index['runs'].items():
        with np.load(source / entry['path'], allow_pickle=False) as saved:
            if (str(saved['run_id']) != run or list(saved['source_feature_names']) != names or
                    list(saved['feature_names']) != token_index['features']):
                raise ValueError(f'token archive mismatch for {run}')
            tokens = saved['tokens'][:, positions]
            continuous = saved['continuous'][:, positions]
            if run in server_runs:
                tokens[:, :socket_columns] = np.nan
                continuous[:, :socket_columns] = np.nan
            arrays = dict(tokens=tokens,
                          continuous=continuous,
                          timing=saved['timing'], timing_names=saved['timing_names'],
                          feature_names=np.asarray(columns),
                          source_feature_names=np.asarray(selected), run_id=saved['run_id'])
        atomic_npz(output / entry['path'], **arrays)
    atomic_json(output / 'token-runs-index.json', dict(token_index,
                features=columns, sourceFeatures=selected))
    boundaries = json.loads((source / 'dataset-boundaries.json').read_text())
    atomic_json(output / 'dataset-boundaries.json',
                {name: boundaries[name] for name in selected if name != 'is_udp'})
    root_index = json.loads((source / 'dataset-index.json').read_text())
    root_columns = root_index['feature_names']
    root_positions = [root_columns.index(name) for name in columns]
    projected_root = project_shards(source, output, root_index, root_positions,
                                    columns, server_runs, socket_columns)
    atomic_json(output / 'dataset-index.json', projected_root)
    window_name = json.loads((source / 'default-dataset.json').read_text())['path']
    source_windows, output_windows = source / window_name, output / window_name
    if not (source_windows / 'post-complete.json').is_file():
        raise ValueError('default source windows are not finalized')
    window_index = json.loads((source_windows / 'dataset-index.json').read_text())
    window_positions = [window_index['feature_names'].index(name) for name in columns]
    projected_windows = project_shards(source_windows, output_windows,
                                       window_index, window_positions, columns,
                                       server_runs, socket_columns)
    atomic_json(output_windows / 'dataset-index.json', projected_windows)
    atomic_json(output_windows / 'dataset-boundaries.json',
                {name: boundaries[name] for name in selected if name != 'is_udp'})
    for relative in ('manifest.json', 'completion-summary.json', 'default-dataset.json',
                     'post-complete.json'):
        shutil.copy2(source / relative, output / relative)
    shutil.copy2(source_windows / 'post-complete.json', output_windows / 'post-complete.json')
    atomic_json(output / 'ue-only-projection.json', dict(sourceCampaign=str(source),
                featurePolicy='UE TCP/application, UE PHY/MAC/RLC/PDCP/RRC; exclude gNB, server, and mixed KPIs',
                serverSocketMask='direct downlink TCP sender observations removed per run',
                serverSocketMaskedRuns=len(server_runs),
                selectedFeatures=selected, excludedFeatures=[n for n in names if n not in selected],
                runs=len(token_index['runs']), windows=window_name))
    print(f'projected {len(token_index["runs"])} runs, {len(selected)}/{len(names)} features'
          f' to {output}', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    arguments = parser.parse_args()
    make(arguments.source, arguments.output)
