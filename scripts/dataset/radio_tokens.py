"""Join ns-3 radio telemetry to the primary UE's minRTT token intervals.

Event and transport-block values summarize observations in [start, end). KPI
values are the latest *completed* one-second interval at token end. Missing
observations remain missing; event counts are zero when a trace was present.
"""

import bisect
import csv
import math
from pathlib import Path


KPI_COLUMNS = (
    'DRB.PdcpSduVolumeDL_kB', 'DRB.PdcpSduVolumeUL_kB',
    'DRB.RlcSduDelayDl_us',
    'DRB.UEThpDl_Mbps', 'DRB.UEThpUl_Mbps', 'dl_prb_symbols',
    'ul_prb_symbols', 'dl_delay_samples',
)
TB_COLUMNS_BY_EVENT = {
    'tx': ('tb_bytes', 'mac_bytes', 'mcs', 'ndi', 'num_symbols'),
    'rx': ('tb_bytes', 'mcs', 'num_symbols', 'tbler', 'crc_pass_model'),
}
TB_TOTALS = {'tb_bytes', 'mac_bytes', 'num_symbols'}
# Upper byte bounds for the 5-bit BSR levels used by NrMacShortBsrCe.
# Level 31 means >150000 B, so only its lower bound can be recovered.
BSR_BYTE_UPPER_BOUNDS = (
    0, 10, 14, 20, 28, 38, 53, 74, 102, 142, 198, 276, 384, 535,
    745, 1038, 1446, 2014, 2806, 3909, 5446, 7587, 10570, 14726,
    20516, 28581, 39818, 55474, 77284, 107669, 150000,
)
# Sib2Received stays in raw RRC events for access diagnostics but is not a
# token feature: its count mostly marks system-information acquisition.
EVENTS = (
    'RandomAccessSuccessful', 'RandomAccessError', 'ConnectionEstablished',
    'ConnectionReconfiguration', 'HandoverEndOk', 'HandoverEndError',
    'RadioLinkFailure', 'CRNTI_RECOVERY', 'CRNTI_MSG3',
    'UE_CTRL_TX', 'UE_CTRL_RX', 'NTN_BOUNDARY_NS', 'HARQ_GENERATED',
    'PDCP_TX', 'PDCP_RX', 'RLC_AM_TX', 'RLC_AM_RX', 'RLC_TX_DROP',
)
CONTROL_MESSAGES = ('UL_DCI', 'DL_DCI', 'DL_CQI', 'MIB', 'SIB1',
                    'RACH_PREAMBLE', 'RAR', 'DL_HARQ', 'SR')
PDU_EVENTS = ('PDCP_TX', 'PDCP_RX', 'RLC_AM_TX', 'RLC_AM_RX', 'RLC_TX_DROP')


def _features():
    names = ['kpi_age_s', *(f'kpi_{c}' for c in KPI_COLUMNS)]
    for direction in ('dl', 'ul'):
        for event in ('tx', 'rx'):
            prefix = f'tb_{direction}_{event}_'
            names.append(prefix + 'age_s')
            for col in TB_COLUMNS_BY_EVENT[event]:
                names.append(prefix + ('ndi_toggle_count_mean' if col == 'ndi' else
                                       col + ('_sum' if col in TB_TOTALS else '_mean')))
        names.extend((f'harq_{direction}_ack_count', f'harq_{direction}_nack_count'))
        if direction == 'ul':
            names.extend(('bsr_ul_estimated_bytes_last', 'bsr_ul_estimated_bytes_max'))
        for event in PDU_EVENTS:
            prefix = f'event_{direction}_{event.lower()}_'
            names.extend((prefix + 'count', prefix + 'size_bytes_sum'))
            if event in ('PDCP_TX', 'PDCP_RX'):
                names.append(prefix + 'sequence_number_advance')
        names.extend((f'event_{direction}_ntn_boundary_count',
                      f'event_{direction}_ntn_boundary_ns_max'))
    # LCIDs identify logical channels, not changing link state. Keep one
    # downlink feature: the number of distinct LCIDs observed in this token,
    # across PDCP/RLC and TX/RX reports. UL LCIDs remain in raw events because
    # they are part of the PDCP sequence-number tracking key, but are not model
    # features.
    names.append('event_dl_lcid_distinct_count')
    for event in EVENTS:
        # UE control traffic keeps its message-specific heads below; a total
        # mixes scheduling, access, and feedback into one cadence measure.
        # NTN boundary total is exactly the DL + UL directional counts above.
        if event not in PDU_EVENTS and event not in (
                'HARQ_GENERATED', 'UE_CTRL_TX', 'UE_CTRL_RX', 'NTN_BOUNDARY_NS'):
            names.append(f'event_{event.lower()}_count')
    for event in ('UE_CTRL_TX', 'UE_CTRL_RX'):
        for msg in CONTROL_MESSAGES:
            # GNB-originated messages cannot appear on UE TX. DL_CQI and
            # DL_HARQ feedback use UE PHY traces, not this UE MAC TX callback.
            if event == 'UE_CTRL_TX' and msg in (
                    'UL_DCI', 'DL_DCI', 'DL_CQI', 'MIB', 'SIB1', 'RAR', 'DL_HARQ'):
                continue
            # This UE MAC RX callback emits only UL_DCI and RAR. Other messages
            # either originate at the UE or are handled outside this callback.
            if event == 'UE_CTRL_RX' and msg in (
                    'DL_DCI', 'DL_CQI', 'MIB', 'SIB1', 'RACH_PREAMBLE',
                    'DL_HARQ', 'SR'):
                continue
            names.append(f'event_{event.lower()}_{msg.lower()}_count')
    return tuple(names)


RADIO_TOKEN_FEATURES = _features()


def _number(value):
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _read(path):
    if not path.exists():
        return []
    with path.open(newline='') as handle:
        return list(csv.DictReader(handle))


def _details(value):
    return dict(part.split('=', 1) for part in value.split(';') if '=' in part)


def _mean(values):
    return sum(values) / len(values) if values else None


def _bsr_level_midpoint_bytes(level):
    """Estimate bytes from a BSR code; level 31 is right-censored."""
    if not level.is_integer() or not 0 <= level <= 31:
        return None
    level = int(level)
    if level == 0:
        return 0.0
    if level == 31:
        return 150001.0  # Lowest possible value, not an invented midpoint.
    return (BSR_BYTE_UPPER_BOUNDS[level - 1] + 1 +
            BSR_BYTE_UPPER_BOUNDS[level]) / 2.0


def _primary_rntis(kpis):
    ids = set()
    for row in kpis:
        if row.get('ue_index') != '0':
            continue
        ids.add(row.get('rnti'))
        ids.update(row.get('rnti_history', '').split('|'))
    return ids - {'', '0', None}


def _primary_imsi(events, rntis):
    for row in events:
        if row.get('rnti') in rntis and 'imsi=' in row.get('details', ''):
            return _details(row['details']).get('imsi')
    return None


def _primary_event(row, rntis, imsi):
    if row.get('event') == 'NTN_BOUNDARY_NS':
        details = _details(row.get('details', ''))
        if row.get('direction') == 'DL':
            return details.get('scope') == 'ue' and details.get('ue_index') == '0'
        if row.get('direction') == 'UL':
            # The gNB receiver is shared across UEs; this is cell context,
            # not an event attributed to the primary UE's own transmission.
            return details.get('scope') == 'gnb' and details.get('gnb_index') == '0'
        return False
    return row.get('rnti') in rntis or (imsi is not None and
           _details(row.get('details', '')).get('imsi') == imsi)


def _range(rows, times, start, end):
    # Input event times are emitted in simulator order. Half-open intervals
    # make an event at a shared boundary belong to exactly one token.
    return rows[bisect.bisect_left(times, start):bisect.bisect_left(times, end)]


def _annotate_ndi_toggles(blocks):
    """Track NDI transitions per direction, RNTI and HARQ process across tokens."""
    previous = {}
    for row in blocks:
        if row['event'] != 'TX' or row['direction'] not in ('DL', 'UL'):
            continue
        ndi = _number(row.get('ndi'))
        process = _number(row.get('harq_process'))
        if ndi not in (0.0, 1.0) or process is None or not process.is_integer() or process < 0:
            continue
        key = (row['direction'], row['rnti'], int(process))
        row['_ndi_process'] = key
        row['_ndi_toggle'] = float(key in previous and previous[key] != ndi)
        previous[key] = ndi


def _summarize_tb(result, rows):
    for direction in ('DL', 'UL'):
        for event in ('TX', 'RX'):
            matching = [r for r in rows if r['direction'] == direction and r['event'] == event]
            prefix = f'tb_{direction.lower()}_{event.lower()}_'
            if event == 'TX':
                toggles = {}
                for row in matching:
                    process = row.get('_ndi_process')
                    if process is not None:
                        toggles[process] = toggles.get(process, 0.0) + row['_ndi_toggle']
                if toggles:
                    result[prefix + 'ndi_toggle_count_mean'] = _mean(list(toggles.values()))
            for col in TB_COLUMNS_BY_EVENT[event.lower()]:
                if col == 'ndi':
                    continue
                values = [v for r in matching if (v := _number(r.get(col))) is not None]
                if values:
                    result[prefix + col + ('_sum' if col in TB_TOTALS else '_mean')] = (
                        sum(values) if col in TB_TOTALS else _mean(values))
                elif col in TB_TOTALS:
                    result[prefix + col + '_sum'] = 0.0


def _summarize_events(result, rows):
    dl_lcids_seen = set()
    dl_lcid_count_key = 'event_dl_lcid_distinct_count'
    for row in rows:
        event = row['event']
        direction = row.get('direction', '').lower()
        if event == 'UE_CTRL_TX':
            direction = 'ul'
        elif event == 'UE_CTRL_RX':
            direction = 'dl'
        key = f'event_{event.lower()}_count'
        if key in result:
            result[key] += 1.0
        details = _details(row.get('details', ''))
        if direction not in ('dl', 'ul'):
            continue
        if event == 'HARQ_GENERATED':
            ack = _number(row.get('value'))
            if ack in (0.0, 1.0):
                result[f'harq_{direction}_{"ack" if ack else "nack"}_count'] += 1.0
        if event in PDU_EVENTS:
            prefix = f'event_{direction}_{event.lower()}_'
            result[prefix + 'count'] += 1.0
            size = _number(row.get('size_bytes'))
            if size is not None:
                result[prefix + 'size_bytes_sum'] += size
            if direction == 'dl':
                value = _number(row.get('lcid'))
                if value is not None and value.is_integer() and value >= 0:
                    lcid = int(value)
                    if lcid not in dl_lcids_seen:
                        dl_lcids_seen.add(lcid)
                        # Reports are consumed in timestamp order. The running
                        # distinct count rises only for a newly seen LCID;
                        # max aggregation yields the token's final count.
                        result[dl_lcid_count_key] = max(
                            result[dl_lcid_count_key] or 0.0,
                            float(len(dl_lcids_seen)))
        if event == 'NTN_BOUNDARY_NS':
            result[f'event_{direction}_ntn_boundary_count'] += 1.0
            value = _number(row.get('value'))
            key = f'event_{direction}_ntn_boundary_ns_max'
            if value is not None:
                result[key] = max(result[key], value) if result[key] is not None else value
        if event in ('UE_CTRL_TX', 'UE_CTRL_RX'):
            key = f'event_{event.lower()}_{row.get("value", "").lower()}_count'
            if key in result:
                result[key] += 1.0
            levels = details.get('bsr_levels')
            if event == 'UE_CTRL_TX' and levels is not None:
                numbers = [_number(x) for x in levels.split(':') if x]
                estimates = ([_bsr_level_midpoint_bytes(x) for x in numbers]
                             if len(numbers) == 4 and all(x is not None for x in numbers)
                             else [])
                if estimates and all(x is not None for x in estimates):
                    total = sum(estimates)
                    result['bsr_ul_estimated_bytes_last'] = total
                    key = 'bsr_ul_estimated_bytes_max'
                    result[key] = max(result[key], total) if result[key] is not None else total


def _summarize_pdcp_advance(result, rows, previous_sn):
    """Sum PDCP SN progress within a token, retaining bearer state across tokens.

    The first observation establishes a baseline. A backwards jump counts as a
    12-bit wrap only when it crosses the upper/lower quarters; other backwards
    jumps re-establish the baseline (for example, after PDCP re-establishment).
    """
    for row in rows:
        event = row.get('event')
        direction = row.get('direction', '').lower()
        if event not in ('PDCP_TX', 'PDCP_RX') or direction not in ('dl', 'ul'):
            continue
        key = f'event_{direction}_{event.lower()}_sequence_number_advance'
        sn = _number(row.get('sequence_number'))
        if sn is None or not sn.is_integer() or not 0 <= sn < 4096:
            continue
        sn = int(sn)
        bearer = (direction, event, row.get('rnti'), row.get('lcid'))
        prior = previous_sn.get(bearer)
        if prior is not None:
            if sn >= prior:
                result[key] += sn - prior
            elif prior >= 3072 and sn < 1024:
                result[key] += 4096 - prior + sn
        previous_sn[bearer] = sn


def attach_radio_tokens(tokens, raw_dir: Path, prefix: str):
    """Mutate token rows with radio features and return the stable feature list."""
    required = (f'{prefix}-kpis.csv', f'{prefix}-transport-blocks.csv',
                f'{prefix}-radio-events.csv')
    missing = [name for name in required if not (raw_dir / name).exists()]
    if missing:
        raise FileNotFoundError(f'incomplete radio telemetry for {prefix}: {missing}')
    kpis = _read(raw_dir / f'{prefix}-kpis.csv')
    blocks = _read(raw_dir / f'{prefix}-transport-blocks.csv')
    events = _read(raw_dir / f'{prefix}-radio-events.csv')
    rntis = _primary_rntis(kpis)
    imsi = _primary_imsi(events, rntis)
    kpis = sorted((r for r in kpis if r.get('ue_index') == '0'),
                  key=lambda r: float(r['time_s']))
    blocks = sorted((r for r in blocks if r.get('rnti') in rntis),
                    key=lambda r: float(r['time_s']))
    _annotate_ndi_toggles(blocks)
    events = sorted((r for r in events if _primary_event(r, rntis, imsi)),
                    key=lambda r: float(r['time_s']))
    kpi_times = [float(r['time_s']) for r in kpis]
    tb_times = [float(r['time_s']) for r in blocks]
    tb_age_times = {(direction, event): [] for direction in ('DL', 'UL')
                    for event in ('TX', 'RX')}
    for row in blocks:
        key = (row['direction'], row['event'])
        if key in tb_age_times:
            tb_age_times[key].append(float(row['time_s']))
    event_times = [float(r['time_s']) for r in events]
    previous_pdcp_sn = {}
    for token in tokens:
        start, end = float(token['t_start_s']), float(token['t_end_s'])
        values = {key: None for key in RADIO_TOKEN_FEATURES}
        if kpis:
            i = bisect.bisect_right(kpi_times, end + 1e-9) - 1
            if i >= 0:
                row = kpis[i]
                values['kpi_age_s'] = max(0.0, end - kpi_times[i])
                for col in KPI_COLUMNS:
                    values['kpi_' + col] = _number(row.get(col))
        if (raw_dir / f'{prefix}-transport-blocks.csv').exists():
            _summarize_tb(values, _range(blocks, tb_times, start, end))
            # Match the half-open token interval: a record exactly at end
            # belongs to the next token; earlier records age across gaps.
            for (direction, event), times in tb_age_times.items():
                i = bisect.bisect_left(times, end) - 1
                if i >= 0:
                    values[f'tb_{direction.lower()}_{event.lower()}_age_s'] = (
                        max(0.0, end - times[i]))
        if (raw_dir / f'{prefix}-radio-events.csv').exists():
            for key in RADIO_TOKEN_FEATURES:
                if key.endswith(('_count', '_size_bytes_sum', '_sequence_number_advance')):
                    values[key] = 0.0
            interval_events = _range(events, event_times, start, end)
            _summarize_events(values, interval_events)
            _summarize_pdcp_advance(values, interval_events, previous_pdcp_sn)
        token.update(values)
    return RADIO_TOKEN_FEATURES
