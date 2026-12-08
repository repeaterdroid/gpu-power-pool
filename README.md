# gpu-power-pool

Dynamic power-budget pooling for Linux machines with **two or more NVIDIA GPUs**.

When multiple GPUs share a power supply, PDU, or wall circuit, static per-card power limits (`nvidia-smi -pl`) force a compromise: you have to cap every GPU low enough for worst-case simultaneous load, which needlessly throttles active cards whenever other cards sit idle or lightly loaded.

`gpu-power-pool` lets all `N` GPUs share one fixed `N × BASE_W` power budget dynamically:

- While load is light or evenly balanced across all GPUs, every card stays at `BASE_W` (**zero NVML writes**).
- When one or more GPUs hit their power limit while other GPUs have spare headroom, under-utilized GPUs lower their limits proportionally and lend their unused watts to the power-capped GPUs (up to `MAX_W`).
- When a lending GPU is actually drawing `<= MIN_W` (for example, an idle GPU drawing `43 W` on hardware whose VBIOS refuses NVML power limits below `100 W`), its **actual `STEP_W`-ceiled draw** (`45 W`) — rather than the `MIN_W` NVML register floor (`100 W`) — is used as its power-budget base, ratcheting up automatically if its sustained sub-`MIN_W` draw rises.
- Lending GPUs are always lowered **before** borrowing GPUs are raised, so total budgeted power (`sum_budget_w`) never exceeds `N × BASE_W`.
- As soon as load arrives on a lending GPU, it reclaims `BASE_W` automatically.

Works with any `2..N` NVIDIA GPUs on Linux that support NVML power management limits (GeForce RTX workstations, homelab multi-GPU rigs, rendering/training boxes, and datacenter servers).

## Example Scenarios

| System & Total Budget (`N × BASE_W`) | Config (`BASE / MIN / MAX`) | Workload State | Enforced Per-GPU Limits & Budget |
|---|---|---|---|
| **2-GPU workstation** (`700 W` PSU/circuit budget) | `350 / 150 / 450 W` | GPU 0 capped on a render/train job; GPU 1 idle at `35 W` | `450 W / 150 W` (`budget = 485 W <= 700 W`; GPU 1 budgeted at `35 W` actual draw, NVML floor `150 W`) |
| **4-GPU rig** (`1,000 W` budget) | `250 / 120 / 350 W` | GPUs 0–1 capped; GPU 2 idle (`45 W`), GPU 3 light (`180 W`) | `350 / 350 / 120 / 250 W` (`budget = 995 W <= 1,000 W`; GPU 2's `205 W` freed headroom covers both borrowers alone, leaving GPU 3 untouched) |
| **8-GPU server** (`1,280 W` budget) | `160 / 100 / 300 W` | 4 GPUs capped; 4 GPUs idle (`43 W`, VBIOS min `100 W`) | `275 × 4` / `100 × 4 W` (`sum_budget_w = 1,280 W`: idle cards budget `45 W`, freeing `115 W` each instead of `60 W`) |
| **Any `N`-GPU system** | Any | All GPUs busy near `BASE_W`, or all GPUs idle | Every GPU stays at `BASE_W` (`0` limit writes) |

## How It Works

Limits are written to NVML only when a card changes role (`base`, `lend`, or `borrow`), keeping steady-state write rate at `0 / min`:

- **Proportional headroom lending & sub-`MIN_W` actual-draw budgeting (`lend`)**: Any GPU drawing at or below `LEND_BELOW_W` (defaults dynamically to `BASE_W - 15`) on both its `0.3 s` (`AVG_S`) and `1.15 s` (`SLOW_AVG_S`) rolling means for `2.5 s` (`ENGAGE_S`) while at least one GPU is power-capped latches a lowered NVML limit at `max(MIN_W, ceil_step(draw + LEND_HEADROOM_W))` (default `LEND_HEADROOM_W=10`, `STEP_W=5`). Many NVIDIA VBIOSes enforce a `100–150 W` minimum NVML power limit even though an idle card draws only `35–75 W`; whenever a lender draws `<= MIN_W`, its power-budget base is set to `ceil_step(max(draw, slow))` (clamped to `[STEP_W, MIN_W]`) while its NVML register stays at `>= MIN_W`. If that lender's sustained `1.15 s` draw later rises while still below `MIN_W`, its budget base ratchets upward automatically (`slow > budget_w + AT_LIMIT_W`) and trims borrowers as needed so `sum_budget_w <= N × BASE_W`. Cards that free the most watts are selected first, and only as many lenders as needed to satisfy borrowers are lowered. No transfer occurs unless every borrower gains at least `MIN_SHARE_W` (`5 W`).
- **Borrowing & hardware `SwPowerCap` detection (`borrow`)**: A GPU qualifies to borrow when its `0.3 s` mean draw comes within `AT_LIMIT_W` (`5 W`) of its limit, or when NVML hardware `SwPowerCap` (`0x4`) reports clock throttling over at least half of that `0.3 s` window while drawing within `RELEASE_W` (`15 W`) of its limit (catching bursty kernels or synchronized multi-GPU jobs where one rank throttles slightly below `BASE_W - AT_LIMIT_W`). Borrowers release their extra watts once `1.15 s` mean draw falls `RELEASE_W` below `BASE_W`.
- **Fast reclaim & anti-flutter cooldown**: If work arrives on a lender and its lowered limit holds it back (`1.15 s` at its lowered cap/`SwPowerCap`, or mean draw within `AT_LIMIT_W` of its lowered limit over up to `RECLAIM_S=3.5 s`), it immediately reclaims `BASE_W` and enters a `RELEND_S` (`10 s`) cooldown.
- **Core & VRAM thermal guards**: Checks GPU core temperature and memory temperature (`NVML_FI_DEV_MEMORY_TEMP`, gracefully skipped on GPUs that do not report VRAM temperature) at `4 Hz`. Any GPU at or above `HOT_C` (`85 °C`) or `HOT_MEM_C` (`90 °C`) does not borrow and immediately drops any borrowed power back to `BASE_W`.
- **Manual override coexistence & crash recovery**: Automatically stands back if you (or another script) change any GPU's limit via `nvidia-smi -pl` — returning only daemon-adjusted GPUs to `BASE_W` without clobbering manual limits, and resuming automatically once every GPU is back at `BASE_W`. Active transitions are recorded in `/run/gpu-power-pool/limits` so `BASE_W` is restored cleanly even after `SIGKILL` or an unexpected reboot.
- **Polling cadence**: Polls NVML power and throttle flags at **10 Hz** while active (`TICK_S=0.1`, matching NVIDIA's ~100 ms PMU averaging window) and **5 Hz** while idle (`IDLE_TICK_S=0.2`), with **4 Hz** limit and temperature checks (`CHECK_S=0.25`).
- **Zero-disk-IO `tmpfs` telemetry**: Atomically writes `/run/gpu-power-pool/telemetry.json` at `1 Hz` (and on every limit change) with per-GPU roles, NVML limits (`limit_w` / `sum_limits_w`) and effective budgeted watts (`budget_w` / `sum_budget_w`), shifted watts, integrated surplus Joules/Wh actually drawn above `BASE_W`, lender pin time and clean control efficiency %, `SwPowerCap` rescues, thermal blocks, a 15-minute (`2 s`) ring buffer, and the last 20 transition events.

> **Note on transient spikes:** NVML power limits bound average board power rather than sub-100 ms transients. Brief draw spikes can still occur when sudden load hits a lending GPU before hardware power capping and lender reclaim settle, so size `N × BASE_W` with normal PSU transient headroom in mind.

## Quick Start

### 1. Check Your GPUs' Supported Power Range
Query NVML's allowed minimum, default, and maximum power limits on your cards:

```sh
nvidia-smi -q -d POWER | grep -E "GPU |Power Limit"
```

`MIN_W` must be `>= Min Power Limit` of every card, `MAX_W` must be `<= Max Power Limit` of every card, and `MIN_W < BASE_W < MAX_W`.

### 2. Install Requirements & Files
Requires Linux with `systemd`, NVIDIA drivers, and Python 3.8+ with `nvidia-ml-py` (`pip install nvidia-ml-py`, which provides `pynvml`).

```sh
sudo install -m 755 gpu-power-pool /usr/local/sbin/gpu-power-pool
sudo install -m 755 gpu-boot-pl /usr/local/bin/gpu-boot-pl
sudo install -m 644 gpu-power-limit.conf /etc/gpu-power-limit.conf
sudo install -m 644 gpu-power-limit.service gpu-power-pool.service /etc/systemd/system/
```

*(If `nvidia-ml-py` is installed inside a virtualenv rather than `/usr/bin/python3`, point `ExecStart=` in `gpu-power-pool.service` — or a `systemctl edit gpu-power-pool` drop-in — at that virtualenv's `python`.)*

### 3. Configure Your Budget
Set your per-GPU sustained budget `BASE_W` in `/etc/gpu-power-limit.conf` (total system budget = `N × BASE_W`):

```ini
# /etc/gpu-power-limit.conf
BASE_W=250
```

Set `MIN_W`, `MAX_W`, and any optional tuning overrides for your GPUs in `/etc/gpu-power-pool.conf`:

```ini
# /etc/gpu-power-pool.conf
MIN_W=120
MAX_W=350
```

Enable and start both services:

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now gpu-power-limit gpu-power-pool
```

## Day-to-Day Operations

```sh
systemctl status gpu-power-pool
journalctl -u gpu-power-pool -f                    # logs one line per limit transition
jq '{mode, diagnosis, live, session}' /run/gpu-power-pool/telemetry.json

sudo touch /run/gpu-power-pool.pause               # temporarily return all GPUs to BASE_W
sudo rm /run/gpu-power-pool.pause                  # resume pooling
sudo touch /run/gpu-power-pool/reset               # zero telemetry session counters

python3 /usr/local/sbin/gpu-power-pool --selftest  # run built-in unit & fuzz tests (no GPU needed)
sudo python3 /usr/local/sbin/gpu-power-pool --once # print one live NVML reading, change nothing
python3 sim_test.py                                # run all 32 full-daemon simulation cases
```

To change `BASE_W` later:

```sh
sudo sed -i 's/^BASE_W=.*/BASE_W=250/' /etc/gpu-power-limit.conf
sudo systemctl stop gpu-power-pool && sudo systemctl restart gpu-power-limit && sudo systemctl start gpu-power-pool
```

Scripts that temporarily set custom power limits can restore the configured boot limit via `nvidia-smi -pl "$(gpu-boot-pl)"`. To guarantee zero race window before applying manual limits during an active split, `touch /run/gpu-power-pool.pause` and wait `2 s` first.

## Configuration Reference

Settings are read from environment variables (`/etc/gpu-power-limit.conf` sets `BASE_W`; `/etc/gpu-power-pool.conf` overrides any pool setting; restart `gpu-power-pool` to apply). Invalid values or hardware-incompatible ranges cause an immediate exit with status `2` (which `gpu-power-pool.service` will not restart-loop).

| Variable | Default | Description |
|---|---|---|
| `BASE_W` | `135` (`160` in sample `.conf`) | Per-GPU base power limit (W); total system pool budget is `N × BASE_W` |
| `MIN_W` | `100` | Minimum limit (W) a lending GPU may be lowered to (`>=` hardware min limit) |
| `MAX_W` | `180` | Maximum limit (W) a borrowing GPU may be raised to (`<=` hardware max limit) |
| `LEND_BELOW_W` | `BASE_W - 15` | GPUs drawing at or below this threshold (W) qualify to lend unused headroom |
| `LEND_HEADROOM_W` | `10` | Headroom cushion (W) kept above a lender's current draw when latching its lowered limit |
| `MIN_SHARE_W` | `5` | Minimum gain per borrower (W) required to enact or keep a split |
| `STEP_W` | `5` | Quantization step (W) for lent and borrowed limits |
| `AT_LIMIT_W` | `5` | Draw margin (W) below current limit considered power-capped |
| `RELEASE_W` | `15` | Margin (W) below `BASE_W` at which a borrower releases its share (and `SwPowerCap` window) |
| `TICK_S` | `0.1` (`10 Hz`) | Active polling interval (s) |
| `IDLE_TICK_S` | `0.2` (`5 Hz`) | Idle polling interval (s) when all GPUs are quiet at `BASE_W` |
| `CHECK_S` | `0.25` (`4 Hz`) | Re-read interval (s) for enforced power limits and core/VRAM temperatures |
| `AVG_S` | `0.3` | Fast rolling window (s) for borrow / `SwPowerCap` detection |
| `SLOW_AVG_S` | `1.15` | Slow rolling window (s) for borrow release and lender qualification / fast reclaim |
| `RECLAIM_S` | `3.5` | Maximum window (s) since lending began for gradual lender reclaim |
| `ENGAGE_S` | `2.5` | Quiet duration (s) required alongside a capped GPU before lending engages |
| `RELEND_S` | `10` | Cooldown (s) after a lender reclaims `BASE_W` before it may lend again |
| `HOT_C` | `85` | GPU core temperature (°C) at or above which borrowing is blocked |
| `HOT_MEM_C` | `90` | GPU memory temperature (°C) at or above which borrowing is blocked |

## Verification

- **State-machine & invariant fuzzing (`--selftest`)**: Validates scripted borrow/lend/reclaim/cooldown/sub-`MIN_W`-ratchet/thermal/`SwPowerCap` scenarios plus 20,000 randomized load ticks across 2, 3, 4, 8, and 10 simulated GPUs (`sum(effective_budgets) <= N × BASE_W`, `MIN_W <= limit <= MAX_W`, `STEP_W` quantization, and zero steady-state churn).
- **Full-daemon fault-injection suite (`sim_test.py`, 32 cases)**: Drives the full daemon main loop against simulated NVML devices, covering proportional headroom lending, sub-`MIN_W` actual-draw budgeting (`43 W` idle draw freeing `115 W`/card at `BASE_W=160` with `0` jitter churn and automatic upward draw ratcheting), sparse lender selection, dynamic `BASE_W - 15` scaling across base limits, `SwPowerCap` (`0x4`) throttling rescue, `>= 90 °C` VRAM thermal shedding, external `nvidia-smi -pl` overrides across 40 race timings, single-card and full-system manual overrides, wedged GPUs (raising `NVMLError` or blocking 4 s per call), refused limit writes, `SIGKILL` recovery, clean `SIGTERM` exit, `/run/gpu-power-pool.pause`, load migration across cards, 2.5 s alternating burst anti-flutter (`< 30` writes/min), and `telemetry.json` surplus Joule accounting.
- **Hardware verification**: Tested on an 8-GPU NVIDIA GA100 Linux machine under fixed node budgets (`8 × 135 W = 1,080 W` and `8 × 160 W = 1,280 W`). During uneven multi-GPU workloads where 4 GPUs were power-capped while 4 GPUs idled near ~75 W (`TP=4, PP=2` prefill), reallocating `35 W` per idle card (`170 W / 100 W` within the same `1,080 W` cap) improved throughput by `+26–35%` while balanced all-GPU workloads produced `0` NVML writes.
