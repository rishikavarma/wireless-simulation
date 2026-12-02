# GPU training on GenAI-ECE

## 1,505-run longer-history delta study

The established 10+10 MinRTT and fixed 10 ms datasets are staged to TACC
scratch as `history-study/source-minrtt` and `history-study/source-fixed10ms`.
Their indexes contain the identical 1,505 run IDs and feature order.
On Lonestar6, `scripts/tacc/extend_history_1505.sbatch` materializes 20+10
and 50+10 windows from those same saved runs. Each new row retains the original
10-token future and its split; only rows without enough earlier history are
omitted. The two CPU jobs also compute training-only input statistics for the
184 bucket targets used in the earlier 10+10 comparison. If the trainer's
feature selection changes, regenerate statistics on TACC with
`scripts/models/precompute_input_stats.py --dataset <windows-directory> --bucket-features <feature-list.json>`;
the signature must list all 184 targets and both
direct inputs (`base_rtt`, `is_udp`). The original 10+10 model applies `log1p`
to `base_rtt` before normalization, so this study does the same.

Transfer only the four finalized `windows-c*-p10` directories from TACC to
`/ssd1/rk32245/datasets/history-study/{minrtt,fixed10ms}/` on GenAI.
Train one delta Transformer per GenAI job:

```bash
bash scripts/genai/history_train.sh minrtt 20 transformer 0 full
bash scripts/genai/history_train.sh fixed10ms 50 transformer 0 full
```

The valid new histories are 20 and 50. The 10+10 delta Transformer results
already exist in `artifacts/unum-1505-comparison` for both tokenizations.
The launcher checks the GPU before use,
uses one selected GPU, and caps each full model job at 11 hours with epoch
checkpoint resume. Recheck occupancy and run jobs individually. The MinRTT
and fixed 10 ms tokenizations have different real-time horizons, so compare
history lengths within each tokenization.

TACC runs ns-3 campaigns, folds/tokenizes telemetry, materializes finalized
window datasets, and prepares the paired signed-change bucket dataset. GenAI-ECE
only receives these finalized datasets and runs model training on one H100 GPU
at a time. Follow the [official GenAI-ECE machine guidelines](https://github.com/jacob-block/GenAI-ECE-Guidelines/).

## Prepare and transfer data

On TACC, after `DATASET` points to a finalized `windows-*` directory, submit
the CPU preparation job:

```bash
DATASET=/path/on/tacc/windows-random-c10-p10-step1-10 \
  bash scripts/tacc/satellite_study.sh prepare-train
```

Wait for the job to finish. It writes `DATASET-delta-buckets` alongside the
absolute dataset and computes training-only input statistics once for each.
Keep both directories on TACC until training and validation are complete;
TACC scratch has a limited retention window.

On the Mac, authenticate to TACC once using the SSH master connection described
in `scripts/tacc/README.md`, then run:

```bash
bash scripts/genai/sync.sh
bash scripts/genai/stage_dataset.sh /path/on/tacc/windows-random-c10-p10-step1-10
```

The stage script uses resumable `rsync` from TACC to the ignored
`local/genai-stage/` cache, then from the Mac to
`/ssd1/rk32245/datasets/` on GenAI. It copies both the absolute and delta
datasets. Pass the absolute TACC path, not a path on the Mac.

## Set up and train

On GenAI, install the small model environment once:

```bash
ssh rk32245@genai1.ece.utexas.edu \
  'bash /home/rk32245/wireless-simulation/scripts/genai/setup.sh'
```

The environment goes to `/ssd1/rk32245/venv`. It installs the official CUDA
12.8 PyTorch wheel plus NumPy and Matplotlib. No ns-3 build or dataset
preparation is needed on GenAI.

Inspect `nvidia-smi` and choose an idle GPU ID. The launcher refuses a GPU
using more than 4 GiB or 20% compute at startup. It uses ordinary Python with
`CUDA_VISIBLE_DEVICES`; the models are not DDP-enabled.

```bash
ssh rk32245@genai1.ece.utexas.edu \
  'bash /home/rk32245/wireless-simulation/scripts/genai/train.sh \
    --dataset /ssd1/rk32245/datasets/windows-random-c10-p10-step1-10 \
    --output /ssd1/rk32245/models/my-study --gpu 0 --mode smoke --dry-run'
```

Remove `--dry-run` to execute. After the smoke comparison succeeds, use
`--mode full` with the same dataset and output root. The default is one
Transformer offset model (`transformer:delta`). Select each other model in a
separate job with `--model`: `transformer:absolute`, `mlp:absolute`,
`lstm:absolute`, `transformer:delta-bucket`, `mlp:delta-bucket`, or
`lstm:delta-bucket`. Full mode rejects `--model all` so seven runs cannot
silently occupy a GPU for an extended period. Each full job is capped at
11 hours (`--max-hours` may lower this). Completed comparisons are skipped;
rerunning an incomplete model resumes from its latest completed epoch. Logs
and results are written under the output root by mode and model name.

For a long run, open `tmux` on GenAI first, launch the same command inside it,
and detach with `Ctrl-b d`. Reattach with `tmux attach -t unum-gpu`:

```bash
ssh -t rk32245@genai1.ece.utexas.edu 'tmux new -s unum-gpu'
```

There is no cluster job queue or GPU reservation on `genai1`. To avoid watching
`nvidia-smi` yourself, run this optional watcher inside `tmux` after the data
is staged. It looks for a GPU with at most 4 GiB used and at most 20% compute
on two checks, 120 seconds apart, then hands it to the training launcher:

```bash
bash /home/rk32245/wireless-simulation/scripts/genai/wait_for_gpu.sh \
  --gpu auto --max-wait-minutes 1440 \
  --dataset /ssd1/rk32245/datasets/windows-random-c10-p10-step1-10 \
  --output /ssd1/rk32245/models/my-study --mode smoke
```

The watcher holds a lock against other watcher instances from this account,
but cannot reserve a GPU against other users. The launcher rechecks occupancy
at startup and returns to waiting if another job got there first. It exits
after its time limit; re-run it if needed. Check with the GenAI admins if you
need a guaranteed reservation or coordinated time slot.

The full per-model budget matches the existing TACC training plan: one `w256` trial,
60 epochs, batch size 256, 250,000 training windows per epoch, 20,000
validation windows, and 200,000 test windows. CPU thread count is capped at 4.
The full launcher requires the TACC-computed `training-input-stats.json` in
each dataset and validates its schema and split before use. Compressed shard
reads and baseline calibration may still limit GPU utilization, so profile
the smoke run before scaling up. Do not occupy additional GPUs to compensate
for slow dataset reads.
