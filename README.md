# gpu-power-pool

Shares one fixed power budget between the node's eight cards. **Installed as a service on the node since
2026-11-26 08:30 PST** (`gpu-power-pool.service`, enabled). Source of truth is this folder; the node has the
daemon at `/usr/local/sbin/gpu-power-pool`, the unit in `/etc/systemd/system/`, and a copy in `~/dsx/`.

**The per-card limit is 160 W since 2026-11-26 08:44** (was 135 W). It lives in one place,
`/etc/gpu-power-limit.conf` (`BASE_W=160`): `gpu-power-limit.service` applies it at boot, this service uses it
as every card's base limit, and scripts that change the limit for a run get the value to put back from
`/usr/local/bin/gpu-boot-pl`. Everything measured below was measured at 135 W.

## Why

With the unlocked cards (110-128 SMs) a long DeepSeek prefill is limited by the 135 W cap, not by compute or
by the links: the four cards of the stage that reads the prompt sit on their cap 97-99% of the time at
700-1,000 MHz, while the other stage's four cards draw about 75 W. Prefill speed follows the power those four
cards get:

| Limit on the prefill cards / the other four | Total cap | Cold prefill, tok/s |
|---|---|---|
| 135 W / 135 W | 1,080 W | 5,130 |
| 160 W / 110 W | 1,080 W | 6,440 |
| 170 W / 100 W (100 W is the card's minimum) | 1,080 W | 6,930 |

(DeepSeek-V4.1 tp4pp2, fixed limits set by hand, `bench/prefill.py`, 2026-11-26. About 52 tok/s per watt
above ~37 W.)

## What it does

Every card keeps its base limit (`BASE_W`) until some card is held back by that limit while other cards draw
less (`<= BASE_W - RELEASE_W`, i.e., **0–145 W** at `BASE_W=160`). Then those under-utilized cards lend their
unused headroom down to `max(MIN_W, ceil_step(draw + LEND_HEADROOM_W))` (e.g., an idle card at `75 W` drops
all the way to `MIN_W=100 W`, while a partially-loaded card at `130 W` drops to `140 W`, lending `20 W` without
throttling itself), and what that frees is shared equally by the cards that are held back, up to `MAX_W`
(240 W). Limits are lowered first and raised second, so their sum never passes cards × `BASE_W` (1,280 W at
160 W; it was 1,080 W at 135 W).

With the base at 160 W and `MAX_W` still 180 W a borrower gains 20 W at most, and two lending cards cover four
borrowers (180 / 180 / 100 / 100 / 160 / 160 / 180 / 180). Raising `MAX_W` (220 W would use everything four
lenders free) is a separate decision: it sets how high a single card may go.

Limits are written only when a card changes role, so a steady load causes no writes:

- **borrow**: the card's mean draw over 0.3 s came within 5 W of its limit, or hardware `SwPowerCap` (`0x4`)
  throttled its clocks over at least half of that 0.3 s window while drawing within 15 W of its limit (preventing
  a power-capped `TP=4` rank from straggling at base while its peers boost). It lets go when its mean over
  1.15 s has fallen 15 W under the base limit, or core/HBM temperature reaches `HOT_C` (85 °C) / `HOT_MEM_C` (90 °C).
- **lend**: any card drawing at or below `LEND_BELOW_W` (`0–145 W` at `BASE_W=160`) for 2.5 s while another card
  was held back latches a proportional lowered limit at `max(MIN_W, ceil_step(draw + 10 W))` so it lends unused
  headroom without throttling itself. It takes its power back when that lowered limit holds it back
  (draw/`SwPowerCap` at its lowered limit for 1.15 s, or a mean within 5 W of it since it started lending,
  over 3.5 s at most), and then does not lend again for 10 s.
- **cadence**: active polling runs at **10 Hz** (`TICK_S=0.1`, matching GA100's 100 ms hardware PMU power update
  period), idle polling at **5 Hz** (`IDLE_TICK_S=0.2`, cutting cold-start wake latency from 1.0 s to 0.2 s), and
  limit/core/HBM thermal checks at **4 Hz** (`CHECK_S=0.25`).
- **telemetry**: writes `/run/gpu-power-pool/telemetry.json` atomically on `tmpfs` at 1 Hz (and on every limit
  change) with live per-card roles, transferred watts, integrated surplus Joules/Wh actually drawn above `BASE_W`,
  lender pin time / clean transfer efficiency %, `SwPowerCap` straggler rescues, HBM thermal blocks, a 15-minute
  2 s history ring buffer, and the last 20 transition events (`touch /run/gpu-power-pool/reset` resets counters).
- Nothing moves unless every borrower gains at least `MIN_SHARE_W` (5 W).

It stands back while anything else has changed a limit (a tuning script, `nvidia-smi -pl`): once the other
tool has finished, the cards that still carry a limit of the daemon's go back to the base limit, the others
are left alone, and it resumes only when every card is at the base limit again. On exit it puts its cards back; if it is
killed first, the next start does (it keeps what it last set in `/run/gpu-power-pool/limits`).

## What it does on each engine

**GLM-5.3 (EXL3, tp4pp2 46+32): nothing.** Both stages are busy during a prefill (about 131 W and 115 W per
card), so no card is quiet enough to lend. Measured live 2026-11-26 08:31-08:40 with the installed service,
then with it paused, same engine:

| | Service on | Paused (135 W fixed) |
|---|---|---|
| 30K-token prompt to the first token | 22.0 s | 22.0 s |
| Decode after it | 74 tok/s | 70 tok/s |
| 1 user, structured / code / prose | 122 / 107 / 84 | 122 / 107 / 84 |
| 8 users | 375 / 274 / 242 | 408 / 271 / 239 |
| Limit writes | 0 | 0 |

(The 8-user and decode-after-prefill figures move about 5% from run to run.)

**DeepSeek-V4.1 (tp4pp2 20+20): this is the case it is for, and the installed rule has not been measured on
it yet.** The first version of the rule (2026-11-26 04:00, replaced the same morning) gave, against fixed
135 W on the same engine: cold prefill 5,386 -> 6,763 tok/s (+26%), a 120K-token prompt in 20.5-21.1 s
instead of 25.4-26.8 s, 1 user decode unchanged (419 / 319 / 219), 8 users 1,388 / 578 / 741 ->
1,462 / 633 / 747. That version rewrote limits about 14 times a second under load (and about 13 times a
second under GLM, for no gain), which is why the rule was changed. The installed rule waits 2 s before it
splits and then holds the split, so short prompts should gain less and long ones about the same or more
(fixed 170 / 100 W gave 7,134 tok/s); that is an expectation, not a measurement.

Power: the limits bound the average, not the peaks. With every card fixed at 135 W the highest half-second
sample of all eight cards was 1,255 W (DeepSeek) and 1,300-1,460 W (GLM); with the first version splitting
170 / 100 W it was 1,443 W on DeepSeek. The extra is the four borrowers' 35 W each, at moments when work
arrives on the lending cards, which overshoot their 100 W limit for a fraction of a second like any card
does. Raising the lenders later would not remove it.

## Use

```sh
systemctl status gpu-power-pool
journalctl -u gpu-power-pool -f                # one line per change of the limits
sudo touch /run/gpu-power-pool.pause           # every card back to the base limit while the file exists
sudo rm /run/gpu-power-pool.pause
sudo systemctl disable --now gpu-power-pool    # off
/opt/gpu-telemetry/venv/bin/python -I /usr/local/sbin/gpu-power-pool --selftest   # the rule, no GPU access
sudo /opt/gpu-telemetry/venv/bin/python -I /usr/local/sbin/gpu-power-pool --once  # one reading, changes nothing
python3 sim_test.py [path to the daemon]       # the whole daemon against simulated cards (28 cases)
```

A tuning script that sets limits needs to do nothing: the daemon stands back. If the script must be sure
that not one of its writes is undone, `touch /run/gpu-power-pool.pause` and wait 2 s before setting limits.

Settings (environment; `BASE_W` comes from `/etc/gpu-power-limit.conf`, the unit sets `MIN_W=100 MAX_W=180`,
`/etc/gpu-power-pool.conf` can override; restart the service to apply): `BASE_W`, `MIN_W`, `MAX_W`, `AT_LIMIT_W` 5,
`RELEASE_W` 15, `LEND_BELOW_W` `BASE_W - RELEASE_W` (`145` at `BASE_W=160`), `LEND_HEADROOM_W` 10, `MIN_SHARE_W` 5,
`STEP_W` 5, `TICK_S` 0.1 (10 Hz), `IDLE_TICK_S` 0.2 (5 Hz), `CHECK_S` 0.25 (4 Hz), `AVG_S` 0.3,
`SLOW_AVG_S` 1.15, `RECLAIM_S` 3.5, `ENGAGE_S` 2.5, `RELEND_S` 10, `HOT_C` 85, `HOT_MEM_C` 90. A value that is not a number, or
a combination that cannot work, makes the daemon exit with code 2 and a message; the unit does not retry
that. Run by hand without the environment, the daemon assumes 135 W and stands back (the self-test and
`sim_test.py` are written for those built-in defaults).

Change the per-card limit (one file, then the two services):

```sh
sudo sed -i 's/^BASE_W=.*/BASE_W=160/' /etc/gpu-power-limit.conf
sudo systemctl stop gpu-power-pool && sudo systemctl restart gpu-power-limit && sudo systemctl start gpu-power-pool
```

Install or update:

```sh
sudo install -m 755 gpu-power-pool /usr/local/sbin/gpu-power-pool
sudo install -m 755 gpu-boot-pl /usr/local/bin/gpu-boot-pl
sudo install -m 644 gpu-power-limit.conf /etc/gpu-power-limit.conf
sudo install -m 644 gpu-power-limit.service gpu-power-pool.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable gpu-power-pool && sudo systemctl restart gpu-power-pool
```

## Checked

- `--selftest`: the rule on scripted readings and 20,000 random ones (sum of limits, range, no change on
  steady loads, no false start when the second stage is only idle until its first chunk).
- `sim_test.py`: the whole daemon on a simulated clock: split and hand-back, both stages busy, an outside
  change of one card and of all eight at 40 timings, hand-set limits at start, pause, a wedged card that
  raises or blocks (seven cards back at base, 7 log lines in an hour, exit within 1 s of SIGTERM), a refused
  set, a quarter-second driver error on a lending or borrowing card, kill during a split with and without
  hand-set limits afterwards (on all cards or on one), load moving to the other stage, alternating load
  (2 writes a minute).
- On the node: reads and a limit write inside the unit's sandbox settings; an outside change on an idle card
  (stood back, resumed); pause; SIGHUP ignored; kill -9 (restarted after 10 s); stop in 0.02 s.
- An independent review of the first version (four reviewers, 2026-11-26) found the limit flutter, the
  reset of hand-set limits by the old `ExecStopPost`, the reboot hold-up on a wedged card, the overwrite
  race and the split left behind when standing back. All are addressed in this version. The last
  reviewer also ran its own fault tests against this version and found two gaps, both fixed the same
  morning (reinstalled 09:18): a card whose put-back failed once was never tried again, so one short driver
  error during a split could leave a card at its lent or borrowed limit and the pool off; and the clean-up
  after a kill was all-or-nothing, so one hand-set card stopped it for the other seven.

## Open points

- The installed rule's gain on DeepSeek is not measured (see above). `ENGAGE_S`, `RECLAIM_S` and
  `LEND_BELOW_W` are first guesses from the first version's traces.
- Not run for hours yet, nor with 16-32 users.
- Nothing has been measured at 160 W: not GLM's or DeepSeek's speed, not the memory temperatures under load
  (at 135 W they reached 46-60 C; GPU0's memory point is validated to 54 C, GPU4's to 63 C).
- Both engine crashes of 2026-11-26 07:52 and 08:20 (uncorrectable memory errors on GPU4, then GPU0) happened
  while a test copy of this daemon was running. The limits had not been written for over two minutes before
  the first and not at all before the second; each card was at the hottest memory temperature its overclocked
  memory point had seen, and after one step down on each card the same test ran clean at the same
  temperatures with the service on. So the daemon is very likely not the cause, but that is not proven.
- `~/dsx/pooltest*.sh` start their own copy of the daemon and predate the service: stop the service first, or
  use `glmtest2.sh` (service on, then paused) as the pattern.
