# gpu-power-pool

A lightweight, zero-churn **10 Hz dynamic GPU power-budget pooling daemon** for multi-GPU NVIDIA Linux servers.

Every GPU keeps its configured base power limit (`BASE_W`) until one or more GPUs become power-capped while peer GPUs have unused power headroom. Under-utilized GPUs then lower their limits proportionally to lend only their unused headroom, and the freed watts are shared equally among power-capped GPUs (up to `MAX_W`). Limits are always lowered first and raised second, so `sum(limits)` never exceeds `N × BASE_W`.

## Motivation

Multi-GPU servers operating under a fixed chassis, PSU, or circuit power budget (`N × BASE_W`) often run asymmetric phases where a subset of GPUs sit on their power limit while other GPUs draw well below theirs — for example:

- **Pipeline-parallel (`PP >= 2`) LLM prefill**, where the active pipeline stage is power-throttled while downstream stages wait or run lightly loaded.
- **Disaggregated prefill / decode** or uneven **MoE** expert routing across GPUs.
- **Multi-tenant / heterogeneous workloads** where only part of the node is compute- or power-bound at a given moment.

Under balanced all-GPU workloads where no GPU has spare headroom to lend, `gpu-power-pool` leaves every card at `BASE_W` and performs **zero NVML writes**.

## How It Works

Limits are written to NVML only when a GPU changes role (`base`, `lend`, or `borrow`), keeping steady-state write frequency at `0 / min`:

- **Proportional headroom lending (`lend`)**: Any GPU drawing at or below `LEND_BELOW_W` (defaults dynamically to `BASE_W - 15`) on both its `0.3 s` (`AVG_S`) and `1.15 s` (`SLOW_AVG_S`) means for `2.5 s` (`ENGAGE_S`) alongside a power-capped GPU latches a lowered limit at `max(MIN_W, ceil_step(draw + LEND_HEADROOM_W))` (default `LEND_HEADROOM_W=10`, `STEP_W=5`). Idle GPUs can drop all the way to `MIN_W`, while partially loaded GPUs lend only unused headroom without throttling themselves. Candidate lenders freeing the most watts are selected first, and only as many lenders as needed to satisfy borrowers are lowered. Nothing moves unless every borrower gains at least `MIN_SHARE_W` (`5 W`).
- **Borrowing & `SwPowerCap` (`0x4`) TP-straggler rescue (`borrow`)**: A GPU qualifies as power-capped when its `0.3 s` mean draw comes within `AT_LIMIT_W` (`5 W`) of its limit, or when hardware `nvmlClocksThrottleReasonSwPowerCap` (`0x4`) throttles its clocks for at least half of that `0.3 s` window while drawing within `RELEASE_W` (`15 W`) of its limit — preventing a power-capped tensor-parallel rank from straggling at `BASE_W` while its peers boost. A borrower releases its share once its `1.15 s` mean draw drops `RELEASE_W` below `BASE_W`.
- **Fast reclaim & cooldown**: If work arrives on a lender and its lowered limit holds it back (`1.15 s` at its lowered cap or `SwPowerCap`, or a mean draw within `AT_LIMIT_W` of its lowered limit over up to `RECLAIM_S=3.5 s`), it immediately reclaims `BASE_W` and waits `RELEND_S` (`10 s`) before lending again.
- **Core & HBM thermal guards**: Polls both GPU core temperature and HBM memory temperature (`NVML_FI_DEV_MEMORY_TEMP`, field `82`) at `4 Hz`. Any GPU at or above `HOT_C` (`85 °C`) or `HOT_MEM_C` (`90 °C`) is excluded from borrowing and immediately sheds borrowed watts back to `BASE_W`.
- **External override coexistence & crash recovery**: Automatically stands back whenever another tool (`nvidia-smi -pl`, tuning scripts) modifies any GPU's limit — restoring only daemon-managed GPUs to `BASE_W` without overwriting externally set limits, and resuming automatically once all GPUs return to `BASE_W`. Active transitions are persisted in `/run/gpu-power-pool/limits` so an unclean kill (`SIGKILL`) or restart restores `BASE_W` on the next start.
- **Cadence**: Polls NVML power and throttle reasons at **10 Hz** while active (`TICK_S=0.1`, matching the 100 ms hardware PMU power averaging window on Ampere/Hopper+), drops to **5 Hz** while idle (`IDLE_TICK_S=0.2`), and checks limits and temperatures at **4 Hz** (`CHECK_S=0.25`).
- **Live `tmpfs` telemetry**: Atomically writes `/run/gpu-power-pool/telemetry.json` at `1 Hz` (and on every limit change) with per-GPU roles, shifted watts, integrated surplus Joules/Wh actually drawn above `BASE_W`, lender pin time and clean control efficiency %, `SwPowerCap` rescues, thermal blocks, a 15-minute (`2 s`) ring buffer, and the last 20 transition events. Creating `/run/gpu-power-pool/reset` resets session counters.

> **Note on transient peaks:** NVML power limits bound average board power rather than sub-100 ms spikes. Brief transient draw overshoots can still occur when sudden load hits a lending GPU during the fraction of a second before hardware power capping and lender reclaim settle.

## Installation & Usage

### Requirements
- Linux with `systemd` and NVIDIA drivers (`nvidia-smi` / NVML with power management limit support)
- Python 3.8+ with `nvidia-ml-py` (`pip install nvidia-ml-py`, which provides `pynvml`)

### Install
If using system Python rather than a virtualenv, adjust `ExecStart=` in `gpu-power-pool.service` (e.g., `/usr/bin/python3 -I /usr/local/sbin/gpu-power-pool`), then install:

```sh
sudo install -m 755 gpu-power-pool /usr/local/sbin/gpu-power-pool
sudo install -m 755 gpu-boot-pl /usr/local/bin/gpu-boot-pl
sudo install -m 644 gpu-power-limit.conf /etc/gpu-power-limit.conf
sudo install -m 644 gpu-power-limit.service gpu-power-pool.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now gpu-power-limit gpu-power-pool
```

Optional overrides (such as raising `MAX_W` above the unit's conservative default of `180`) can be placed in `/etc/gpu-power-pool.conf`:

```ini
MAX_W=240
```

### Operations

```sh
systemctl status gpu-power-pool
journalctl -u gpu-power-pool -f                  # logs one line per limit transition
sudo touch /run/gpu-power-pool.pause             # temporarily return all GPUs to BASE_W
sudo rm /run/gpu-power-pool.pause                # resume pooling
sudo touch /run/gpu-power-pool/reset             # zero telemetry session counters
python3 /usr/local/sbin/gpu-power-pool --selftest  # run state-machine & fuzz tests (no GPU needed)
sudo python3 /usr/local/sbin/gpu-power-pool --once # print one live reading, change nothing
python3 sim_test.py                              # run all 29 full-daemon simulation cases
```

Change the per-GPU base budget (`BASE_W`) in `/etc/gpu-power-limit.conf` and apply cleanly:

```sh
sudo sed -i 's/^BASE_W=.*/BASE_W=160/' /etc/gpu-power-limit.conf
sudo systemctl stop gpu-power-pool && sudo systemctl restart gpu-power-limit && sudo systemctl start gpu-power-pool
```

Scripts that temporarily override power limits can restore the configured boot limit via `nvidia-smi -pl "$(gpu-boot-pl)"`. To guarantee zero race window before applying manual limits during an active split, `touch /run/gpu-power-pool.pause` and wait `2 s` first.

## Configuration

Settings are read from environment variables (`/etc/gpu-power-limit.conf` sets `BASE_W`; `/etc/gpu-power-pool.conf` overrides any pool parameter; restart `gpu-power-pool` to apply). Invalid values or inconsistent combinations cause an immediate exit with status `2` (which `gpu-power-pool.service` does not restart-loop).

| Variable | Default | Description |
|---|---|---|
| `BASE_W` | `135` (`160` in `.conf` / unit) | Per-GPU base power limit (W); total node pool budget is `N × BASE_W` |
| `MIN_W` | `100` | Minimum limit (W) a lending GPU may be lowered to |
| `MAX_W` | `180` | Maximum limit (W) a borrowing GPU may be raised to |
| `LEND_BELOW_W` | `BASE_W - 15` | GPUs drawing at or below this threshold (W) qualify to lend unused headroom |
| `LEND_HEADROOM_W` | `10` | Cushion (W) kept above a lender's current draw when latching its lowered limit |
| `MIN_SHARE_W` | `5` | Minimum gain per borrower (W) required to enact or keep a split |
| `STEP_W` | `5` | Quantization step (W) for lent and borrowed limits |
| `AT_LIMIT_W` | `5` | Draw margin (W) below current limit considered power-capped |
| `RELEASE_W` | `15` | Margin (W) below `BASE_W` at which a borrower releases its share (and `SwPowerCap` borrow window) |
| `TICK_S` | `0.1` (`10 Hz`) | Active polling interval (s) |
| `IDLE_TICK_S` | `0.2` (`5 Hz`) | Idle polling interval (s) when all GPUs are quiet at `BASE_W` |
| `CHECK_S` | `0.25` (`4 Hz`) | Re-read interval (s) for enforced power limits and core/HBM temperatures |
| `AVG_S` | `0.3` | Fast rolling window (s) for borrow / `SwPowerCap` detection |
| `SLOW_AVG_S` | `1.15` | Slow rolling window (s) for borrow release and lender qualification / fast reclaim |
| `RECLAIM_S` | `3.5` | Maximum window (s) since lending began for gradual lender reclaim |
| `ENGAGE_S` | `2.5` | Quiet duration (s) required alongside a capped GPU before lending engages |
| `RELEND_S` | `10` | Cooldown (s) after a lender reclaims `BASE_W` before it may lend again |
| `HOT_C` | `85` | GPU core temperature (°C) at or above which borrowing is blocked |
| `HOT_MEM_C` | `90` | HBM memory temperature (°C) at or above which borrowing is blocked |

## Verification

- **State-machine & invariant fuzzing (`--selftest`)**: Validates scripted prefill/decode/reclaim/cooldown/thermal/`SwPowerCap` scenarios plus 20,000 randomized load ticks across 2, 3, 4, 8, and 10 GPUs (`sum(limits) <= N × BASE_W`, `MIN_W <= limit <= MAX_W`, `STEP_W` quantization, and zero steady-state churn).
- **Full-daemon simulation (`sim_test.py`, 29 cases)**: Exercises the complete daemon loop on a simulated clock against fake NVML cards, covering proportional headroom lending, dynamic `BASE_W - 15` scaling across base limits, `SwPowerCap` (`0x4`) TP-straggler rescue, HBM `>= 90 °C` thermal shedding, external `nvidia-smi -pl` overrides across 40 hand-back timings, single-card and full-node manual overrides, wedged GPUs (raising `NVMLError` or blocking 4 s per call), refused limit writes, `SIGKILL` recovery, clean `SIGTERM` exit, `/run/gpu-power-pool.pause`, stage-to-stage load migration, 2.5 s alternating burst anti-flutter (`< 30` writes/min), and `telemetry.json` surplus Joule integration.
- **Hardware validation**: Verified on an 8-GPU NVIDIA GA100 Linux server running `TP=4, PP=2` LLM inference under fixed node budgets (`8 × 135 W = 1,080 W` and `8 × 160 W = 1,280 W`). On pipeline-parallel long-context prefill (DeepSeek-V4.1 `tp4pp2`, where one 4-GPU stage sits on its power cap while the other 4-GPU stage idles around ~75 W), shifting `35 W` per idle GPU (`170 W / 100 W` within the same `1,080 W` total cap) increased cold prefill throughput from `5,130 tok/s` to `6,930 tok/s` (`+35%`, and `+26%` end-to-end on 120K-token prompts), while balanced two-stage workloads (GLM `tp4pp2`) produced `0` NVML limit writes and no decode regression.
