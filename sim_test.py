#!/usr/bin/env python3
"""sim_test.py [DAEMON]: drive the whole gpu-power-pool daemon (main loop included) against fake cards on a
simulated clock. No GPU, no root; runs anywhere Python does. Each case prints one line; exit 1 if any fails.

The fake card: its draw is min(what the load wants, what its limit allows); a lowered limit is followed with
a lag (70 W/s), a raised one at once. A wedged card either raises NVMLError or blocks for some seconds."""
import heapq, importlib.machinery, importlib.util, json, os, signal as real_signal, sys, tempfile, types

HERE = os.path.dirname(os.path.abspath(__file__))
DAEMON = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "gpu-power-pool")
S0, S1 = (0, 1, 6, 7), (2, 3, 4, 5)


class NVMLError(Exception):
    pass


class EndOfSim(BaseException):
    pass


class Sim:
    def __init__(self, n=8, base=135.0, t_end=60.0, tmp=None):
        self.t, self.n, self.t_end = 0.0, n, t_end
        self.limit = [base] * n
        self.cap, self.cap_t = [base - 2] * n, 0.0
        self.events, self.seq = [], 0
        self.load = lambda t, i: 45.0
        self.swcap = lambda t, i: False
        self.core_temp = lambda t, i: 30
        self.hbm_temp = lambda t, i: 48
        self.wedged, self.refused = {}, set()
        self.logs, self.sets = [], []
        self.base = base
        self.max_sum = sum(self.limit)
        self.max_budget_sum = int(round(n * base))
        self.max_draw_sum = 0.0
        self.handlers, self.stop_event = {}, None
        self.tmp = tmp or tempfile.mkdtemp(prefix="gpp-sim-")
        self.pause_file = os.path.join(self.tmp, "pause")
        self.state_file = os.path.join(self.tmp, "run", "limits")

    def at(self, t, fn):
        heapq.heappush(self.events, (t, self.seq, fn)); self.seq += 1

    def advance(self, dt):
        end = self.t + dt
        while self.events and self.events[0][0] <= end:
            t, _, fn = heapq.heappop(self.events)
            self.t = max(self.t, t)
            fn(self)
        self.t = end
        if self.t >= self.t_end:
            raise EndOfSim()

    def _caps(self):
        dt, self.cap_t = self.t - self.cap_t, self.t
        for i in range(self.n):
            tgt = self.limit[i] - 2
            self.cap[i] = tgt if tgt >= self.cap[i] else max(tgt, self.cap[i] - 70.0 * dt)

    def draw(self, i):
        self._caps()
        return min(self.load(self.t, i), self.cap[i])

    def ext_set(self, i, w):
        self._caps(); self.limit[i] = float(w); self.sets.append((self.t, "ext", i, w))

    def lim(self):
        return [int(round(x)) for x in self.limit]

    def daemon_sets(self, since=0.0):
        return [s for s in self.sets if s[1] == "daemon" and s[0] >= since]

    def pause(self, on):
        if on:
            open(self.pause_file, "w").close()
        elif os.path.exists(self.pause_file):
            os.unlink(self.pause_file)


def fake_nv(sim):
    m = types.ModuleType("pynvml")
    m.NVMLError, m.NVML_TEMPERATURE_GPU = NVMLError, 0

    def call(i, cost):
        w = sim.wedged.get(i)
        if w:
            sim.advance(w.get("block", 0.0) or 0.0002)
            if w["mode"] == "raise":
                raise NVMLError("Unknown Error")
        else:
            sim.advance(cost)

    def setlim(i, mw):
        call(i, 0.005)
        if i in sim.refused:
            raise NVMLError("Unknown Error")
        sim._caps(); sim.limit[i] = mw / 1000.0; sim.sets.append((sim.t, "daemon", i, mw / 1000.0))
        sim.max_sum = max(sim.max_sum, sum(sim.limit))

    def _sample_power(i):
        call(i, 0.0005)
        w = sim.draw(i)
        sim.max_draw_sum = max(sim.max_draw_sum, sum(sim.draw(j) for j in range(sim.n)))
        return int(w * 1000)

    m.nvmlInit = lambda: None
    m.nvmlShutdown = lambda: None
    m.nvmlDeviceGetCount = lambda: sim.n
    m.nvmlDeviceGetHandleByIndex = lambda i: (call(i, 0.0005), i)[1]
    m.nvmlDeviceGetPowerManagementLimitConstraints = lambda i: [100000, 300000]
    m.nvmlDeviceGetPowerUsage = _sample_power
    m.nvmlDeviceGetPowerManagementLimit = lambda i: (call(i, 0.0005), int(sim.limit[i] * 1000))[1]
    m.nvmlDeviceGetTemperature = lambda i, _: (call(i, 0.0005), int(sim.core_temp(sim.t, i)))[1]
    m.nvmlDeviceGetCurrentClocksThrottleReasons = lambda i: (call(i, 0.0002), 0x4 if sim.swcap(sim.t, i) else 0)[1]
    m.nvmlDeviceGetFieldValues = lambda i, fids: (
        call(i, 0.0002),
        [types.SimpleNamespace(fieldId=f, nvmlReturn=0, value=types.SimpleNamespace(uiVal=int(sim.hbm_temp(sim.t, i))))
         for f in fids],
    )[1]
    m.nvmlDeviceSetPowerManagementLimit = setlim
    return m


def run(sim, argv=()):
    """Run the daemon's main() until it returns or the simulated time is up. Returns its exit code, or None."""
    loader = importlib.machinery.SourceFileLoader("gpp_under_test", DAEMON)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("gpp_under_test", loader))
    loader.exec_module(mod)

    class Event:
        def __init__(self):
            self.flag = False
            sim.stop_event = self

        def set(self):
            self.flag = True

        def is_set(self):
            return self.flag

        def wait(self, dt):
            left = dt
            while left > 1e-9 and not self.flag:       # a real Event.wait returns as soon as it is set
                step = min(0.02, left)
                sim.advance(step); left -= step
            return self.flag

    orig_step = mod.Pool.step

    def checked_step(pool_self, *a, **kw):
        out = orig_step(pool_self, *a, **kw)
        sim.max_budget_sum = max(sim.max_budget_sum, sum(pool_self.effective_budgets(out)))
        return out

    mod.Pool.step = checked_step
    mod.time = types.SimpleNamespace(monotonic=lambda: sim.t, strftime=lambda f: "")
    mod.threading = types.SimpleNamespace(Event=Event)
    mod.signal = types.SimpleNamespace(SIGTERM=real_signal.SIGTERM, SIGINT=real_signal.SIGINT, SIG_IGN=None,
                                       signal=lambda s, h: sim.handlers.__setitem__(s, h))
    mod.PAUSE_FILE, mod.STATE_FILE = sim.pause_file, sim.state_file
    mod.log = lambda msg: sim.logs.append((sim.t, msg))
    sys.modules["pynvml"] = fake_nv(sim)
    old_argv, sys.argv = sys.argv, ["gpu-power-pool", *argv]
    try:
        return mod.main()
    except EndOfSim:
        return None
    finally:
        sys.argv = old_argv


def sigterm(sim):
    sim.handlers[real_signal.SIGTERM](real_signal.SIGTERM, None)


def prefill(t0, t1, busy=S0):
    return lambda t, i: (250.0 if i in busy else 76.0) if t0 <= t < t1 else 45.0


SPLIT = [180 if i in S0 else 100 for i in range(8)]
BASE = [135] * 8
results = []


def case(name, ok, detail=""):
    results.append(ok)
    print(("ok   " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


def logged(sim, text):
    return [t for t, m in sim.logs if text in m]


# 1. a long prefill, then decode on every card, then idle
sim = Sim(t_end=60)
sim.load = lambda t, i: (250.0 if i in S0 else 76.0) if 5 <= t < 25 else 128.0 if 25 <= t < 40 else 45.0
mid = {}
sim.at(15, lambda s: mid.update(l=s.lim()))
sim.at(27.5, lambda s: mid.update(d=s.lim()))
run(sim)
first = min((s[0] for s in sim.daemon_sets()), default=None)
case("prefill: split 180/100 (76 W draw budgets 80 W) within 3 s of start, held", mid["l"] == SPLIT and first is not None and 6.5 <= first <= 8.0, f"first write {first}")
case("decode after it: everybody back at base within 2.5 s", mid["d"] == BASE, str(mid["d"]))
case("... and budgeted & actual cluster power never passed 1,080 W",
     sim.max_budget_sum <= 1080 and sim.max_draw_sum <= 1080 + 1e-6,
     f"budget={sim.max_budget_sum} draw={sim.max_draw_sum:.1f}")
case("... with 16 limit writes in all (one split, one hand-back)", len(sim.daemon_sets()) == 16, str(len(sim.daemon_sets())))

# 2. both stages busy (all cards > 120 W, near cap), then eight-user decode around the cap: no writes at all
sim = Sim(t_end=120)
sim.load = lambda t, i: (250.0 if i in S0 else 124.0) if t < 60 else 124.0 + 10.0 * ((i * 7 + int(t * 3)) % 3) / 2
run(sim)
case("both stages busy / all cards near their cap: no limit writes", len(sim.daemon_sets()) == 0, str(len(sim.daemon_sets())))

# 3. something else sets one card while the split is in place
sim = Sim(t_end=80)
sim.load = prefill(2, 80)
sim.at(20, lambda s: s.ext_set(3, 250))
snap = {}
sim.at(23, lambda s: snap.update(a=s.lim()))
sim.at(40, lambda s: s.ext_set(3, 135))
sim.at(50, lambda s: snap.update(b=s.lim()))
run(sim)
case("outside change of one card: its limit stays, the daemon's other cards go back to base",
     snap["a"] == [135, 135, 135, 250, 135, 135, 135, 135], str(snap["a"]))
case("... and the pool resumes when that card is back at base", snap["b"] == SPLIT, str(snap["b"]))

# 4. something else sets all eight cards, one by one, right at a hand-back: none of its values is overwritten
bad = 0
for k in range(40):
    sim = Sim(t_end=40)
    sim.load = lambda t, i: (250.0 if i in S0 else 76.0) if 2 <= t < 20 else 128.0
    t0 = 19.5 + 0.1 * k
    for i in range(8):
        sim.at(t0 + 0.04 * i, lambda s, i=i: s.ext_set(i, 250))
    run(sim)
    bad += sim.lim() != [250] * 8
case("nvidia-smi -pl 250 around a hand-back, 40 timings: every card keeps 250 W", bad == 0, f"{bad} of 40 overwritten")

# 5. limits are not at base at start: no writes, ever
sim = Sim(t_end=60)
sim.limit = [250.0] * 8
sim.load = prefill(2, 60)
run(sim)
case("started under hand-set limits: no writes", len(sim.daemon_sets()) == 0 and bool(logged(sim, "standing back")))

# 6. pause file
sim = Sim(t_end=60)
sim.load = prefill(2, 60)
sim.at(20, lambda s: s.pause(True))
sim.at(22, lambda s: snap.update(p=s.lim()))
sim.at(30, lambda s: s.pause(False))
sim.at(45, lambda s: snap.update(q=s.lim()))
run(sim)
sim.pause(False)
case("pause file: base within 2 s, split again after it is removed", snap["p"] == BASE and snap["q"] == SPLIT, f"{snap['p']} {snap['q']}")

# 7. a card wedges (calls raise) while the split is in place; then SIGTERM
sim = Sim(t_end=4000)
sim.load = prefill(2, 4000)
sim.at(20, lambda s: s.wedged.update({2: {"mode": "raise"}}))
sim.at(30, lambda s: snap.update(w=s.lim()))
sim.at(3600, sigterm)
rc = run(sim)
lines = len([1 for t, m in sim.logs if t >= 20])
case("wedged card (raises): the other seven are back at base, card 2 keeps 100 W",
     snap["w"] == [135, 135, 100, 135, 135, 135, 135, 135], str(snap["w"]))
case("... one hour of it: fewer than 20 log lines, and SIGTERM ends it within 1 s", lines < 20 and rc == 0 and sim.t - 3600 < 1.0, f"{lines} lines, exit after {sim.t - 3600:.2f} s")

# 8. a card wedges and every call to it blocks 4 s; SIGTERM while it does
sim = Sim(t_end=400)
sim.load = prefill(2, 400)
sim.at(20, lambda s: s.wedged.update({2: {"mode": "raise", "block": 4.0}}))
sim.at(100, sigterm)
rc = run(sim)
case("wedged card (each call blocks 4 s): exit within 15 s of SIGTERM", rc == 0 and sim.t - 100 < 15, f"{sim.t - 100:.1f} s")

# 9. a set is refused on one card: no crash, the others go back to base
sim = Sim(t_end=60)
sim.load = prefill(2, 60)
sim.refused.add(6)
rc = run(sim)
case("a refused set: no crash, no card left above base", rc is None and max(sim.lim()) <= 135 and sim.max_sum <= 1080, f"{sim.lim()} max sum {sim.max_sum}")

# 10. killed while the split is in place: the next start puts the limits back
sim = Sim(t_end=20)
sim.load = prefill(2, 400)
run(sim)                                   # the simulated time runs out = SIGKILL
left = sim.lim()
sim2 = Sim(t_end=5, tmp=sim.tmp)
sim2.limit = [float(x) for x in left]
sim2.at(1, lambda s: snap.update(r=s.lim()))
run(sim2)
case("killed during a split: the next start puts every card back to base first", left == SPLIT and snap["r"] == BASE, f"{left} -> {snap['r']}")

# 11. killed during a split, then someone sets 250 W by hand: the next start leaves that alone
sim = Sim(t_end=20)
sim.load = prefill(2, 400)
run(sim)
sim2 = Sim(t_end=30, tmp=sim.tmp)
sim2.limit = [250.0] * 8
run(sim2)
case("killed during a split, limits then set by hand: the next start writes nothing", len(sim2.daemon_sets()) == 0 and sim2.lim() == [250] * 8)

# 11b. killed during a split, then ONE card set by hand: the next start puts the other seven back and leaves that one
sim = Sim(t_end=20)
sim.load = prefill(2, 400)
run(sim)
sim2 = Sim(t_end=30, tmp=sim.tmp)
sim2.limit = [float(x) for x in sim.lim()]
sim2.limit[3] = 250.0
run(sim2)
case("killed during a split, one card then set by hand: the other seven go back to base, that card stays",
     sim2.lim() == [135, 135, 135, 250, 135, 135, 135, 135], str(sim2.lim()))

# 11c. one short NVML error on a card during a split: nothing stays stuck
for who, card in (("lender", 2), ("borrower", 0)):
    sim = Sim(t_end=120)
    sim.load = lambda t, i: (250.0 if i in S0 else 76.0) if 2 <= t < 60 else 45.0
    sim.at(9.0, lambda s, card=card: s.wedged.update({card: {"mode": "raise"}}))
    sim.at(9.25, lambda s, card=card: s.wedged.pop(card))
    sim.at(40, lambda s: snap.update(e=s.lim()))
    run(sim)
    case(f"a 0.25 s NVML error on a {who} during a split: the pool is back at work afterwards, base at the end",
         snap["e"] == SPLIT and sim.lim() == BASE and bool(logged(sim, "managing")[1:]), f"{snap['e']} -> {sim.lim()}")

# 11d. a card refuses its set while the pool is paused during a split: tried again, no card left behind
sim = Sim(t_end=60)
sim.load = prefill(2, 60)
sim.at(19.9, lambda s: s.refused.add(4))
sim.at(20, lambda s: s.pause(True))
sim.at(26, lambda s: s.refused.discard(4))
sim.at(30, lambda s: snap.update(pp=s.lim()))
sim.at(31, lambda s: s.pause(False))
run(sim)
sim.pause(False)
case("a set refused during a pause: the card is put back once it accepts", snap["pp"] == BASE, str(snap["pp"]))

# 12. SIGTERM during a split: back to base, exit 0, state file gone
sim = Sim(t_end=60)
sim.load = prefill(2, 60)
sim.at(20, sigterm)
rc = run(sim)
case("SIGTERM during a split: base, exit 0, nothing left behind",
     rc == 0 and sim.lim() == BASE and not os.path.exists(sim.state_file)
     and sim.max_budget_sum <= 1080 and sim.max_draw_sum <= 1080 + 1e-6,
     f"rc {rc} {sim.lim()}")

# 13. the load moves to the other four cards
sim = Sim(t_end=60)
sim.load = lambda t, i: (250.0 if (i in S0) == (t < 25) else 76.0) if t >= 2 else 45.0
sim.at(24, lambda s: snap.update(m1=s.lim()))
sim.at(40, lambda s: snap.update(m2=s.lim()))
run(sim)
case("load moves to the other stage: the split follows",
     snap["m1"] == SPLIT and snap["m2"] == [100 if i in S0 else 180 for i in range(8)]
     and sim.max_budget_sum <= 1080 and sim.max_draw_sum <= 1080 + 1e-6,
     f"{snap['m2']} max budget {sim.max_budget_sum} draw {sim.max_draw_sum:.1f}")

# 14. short prefills and decodes taking turns every 1-3 s for ten minutes: how many writes?
sim = Sim(t_end=600)
sim.load = lambda t, i: (250.0 if i in S0 else 76.0) if int(t / 2.5) % 2 == 0 else 128.0
run(sim)
per_min = len(sim.daemon_sets()) / 10
case("prefill and decode alternating every 2.5 s: under 30 limit writes a minute",
     per_min < 30 and sim.max_budget_sum <= 1080 and sim.max_draw_sum <= 1080 + 1e-6,
     f"{per_min:.0f} a minute")

# 15. settings that cannot work are refused with exit 2
os.environ["MIN_W"] = "140"
sim = Sim(t_end=5)
rc = run(sim)
del os.environ["MIN_W"]
case("MIN_W above BASE_W: exit 2, no writes", rc == 2 and not sim.daemon_sets(), f"rc {rc}")

# 16. TP=4 straggler card under SwPowerCap (0x4) drawing 125 W (< BASE - 5) still borrows with its peers
sim = Sim(t_end=25)
sim.load = lambda t, i: (125.0 if i == 6 else 250.0 if i in S0 else 76.0) if t >= 2 else 45.0
sim.swcap = lambda t, i: (i in S0) and t >= 2
sim.at(12, lambda s: snap.update(sc=s.lim()))
run(sim)
tpath = os.path.join(os.path.dirname(sim.state_file), "telemetry.json")
tdat = json.loads(open(tpath).read()) if os.path.exists(tpath) else {}
case("SwPowerCap (0x4) straggler at 125 W: joins TP=4 split and logs rescue",
     snap["sc"] == SPLIT and tdat.get("session", {}).get("swcap_rescues", 0) >= 1,
     f"{snap['sc']} rescues={tdat.get('session', {}).get('swcap_rescues')}")

# 17. HBM temperature guard (HOT_MEM_C = 90 C) blocks/drops borrowing even when core is cool (55 C)
sim = Sim(t_end=35)
sim.load = prefill(2, 35)
sim.core_temp = lambda t, i: 55
sim.hbm_temp = lambda t, i: 91 if (i == 0 and t >= 15) else 62
sim.at(12, lambda s: snap.update(hb1=s.lim()))
sim.at(18, lambda s: snap.update(hb2=s.lim()))
run(sim)
tdat = json.loads(open(os.path.join(os.path.dirname(sim.state_file), "telemetry.json")).read())
case("HBM >= 90 C while core is 55 C: card 0 drops back to base, peers keep split",
     snap["hb1"] == SPLIT and snap["hb2"][0] == 135 and snap["hb2"][1] > 135
     and tdat["session"]["thermal_blocks"] >= 1,
     f"{snap['hb1']} -> {snap['hb2']}")

# 18. telemetry.json integrates real surplus Joules above base and honors reset trigger
sim = Sim(t_end=32)
sim.load = lambda t, i: (250.0 if i in S0 else 76.0) if 2 <= t < 22 else 45.0
rdir = os.path.dirname(sim.state_file)
sim.at(21, lambda s: snap.update(tm=json.loads(open(os.path.join(rdir, "telemetry.json")).read())))
sim.at(25, lambda s: open(os.path.join(rdir, "reset"), "w").close())
sim.at(28, lambda s: snap.update(tm2=json.loads(open(os.path.join(rdir, "telemetry.json")).read())))
run(sim)
s1, s2 = snap["tm"]["session"], snap["tm2"]["session"]
case("telemetry.json tracks surplus Joules, clean efficiency, history, and resets cleanly",
     s1["surplus_joules"] > 1000 and s1["episodes"] == 1 and s1["clean_efficiency_pct"] > 95
     and len(snap["tm"]["history"]["ts"]) >= 5 and s2["surplus_joules"] == 0 and s2["episodes"] == 0,
     f"J={s1['surplus_joules']} eff={s1['clean_efficiency_pct']}% -> after reset J={s2['surplus_joules']}")

# 19. Default LEND_BELOW_W = BASE_W - 15 at BASE_W=160 (145 W), MAX_W=240: partial-load cards lend unused headroom,
#     and a single lender spiking to 155 W reclaims 160 W while remaining lenders keep boosting S0
os.environ["BASE_W"] = "160"
os.environ["MAX_W"] = "240"
sim = Sim(base=160.0, t_end=35)
s1_draws = {2: 75.0, 3: 115.0, 4: 130.0, 5: 142.0}
sim.load = lambda t, i: (250.0 if i in S0 else (155.0 if (i == 3 and t >= 20) else s1_draws[i])) if t >= 2 else 45.0
sim.at(12, lambda s: snap.update(p1=s.lim()))
sim.at(25, lambda s: snap.update(p2=s.lim()))
run(sim)
del os.environ["BASE_W"]
del os.environ["MAX_W"]
case("proportional lending at BASE=160 (card 2 @ 75 W budgets 75 W): latches 100/125/140/160 -> 195 W and reclaims",
     snap["p1"] == [195, 195, 100, 125, 140, 160, 195, 195]
     and snap["p2"] == [180, 180, 100, 180, 140, 160, 180, 180]
     and sim.max_budget_sum <= 1280 and sim.max_draw_sum <= 1280 + 1e-6,
     f"{snap['p1']} -> {snap['p2']} max_budget={sim.max_budget_sum} max_draw={sim.max_draw_sum:.1f}")

# 20. LEND_BELOW_W tracks BASE_W - 15 dynamically (165 W at BASE_W=180) and stays decoupled from RELEASE_W
os.environ["BASE_W"] = "180"
os.environ["MAX_W"] = "240"
os.environ["RELEASE_W"] = "10"
sim = Sim(base=180.0, t_end=14)
rdir20 = os.path.dirname(sim.state_file)
sim.load = lambda t, i: (250.0 if i in S0 else 162.0) if t >= 2 else 45.0
sim.at(11, lambda s: snap.update(p20=s.lim(), tm20=json.loads(open(os.path.join(rdir20, "telemetry.json")).read())))
run(sim)
del os.environ["BASE_W"]
del os.environ["MAX_W"]
del os.environ["RELEASE_W"]
case("LEND_BELOW_W defaults dynamically to BASE_W - 15 (165 W at BASE=180, independent of RELEASE_W)",
     snap["tm20"]["config"]["lend_below_w"] == 165.0
     and snap["p20"] == [185, 185, 175, 175, 175, 175, 185, 185] and sim.max_budget_sum <= 1440,
     f"lend_below_w={snap['tm20']['config']['lend_below_w']} lim={snap['p20']}")

# 21. Sub-100 W actual-draw budgeting (BASE=160, MIN=100, MAX=300): 4 idle cards at ~43 W (with jitter) budget 45 W
#     to boost 4 active cards to 275 W (+115 W/card vs +60 W), then ratchet down to 235 W if idle draw rises to 82 W
os.environ["BASE_W"] = "160"
os.environ["MIN_W"] = "100"
os.environ["MAX_W"] = "300"
sim = Sim(base=160.0, t_end=30)
rdir21 = os.path.dirname(sim.state_file)
sim.load = lambda t, i: (
    (300.0 if i in S0 else (82.0 if t >= 18 else 42.0 + 2.4 * ((i + int(t * 7)) % 2)))
    if t >= 2 else 43.0
)
sim.at(10, lambda s: snap.update(w10=len(s.daemon_sets())))
sim.at(17, lambda s: snap.update(
    p21a=s.lim(), w17=len(s.daemon_sets()),
    tm21a=json.loads(open(os.path.join(rdir21, "telemetry.json")).read()),
))
sim.at(26, lambda s: snap.update(
    p21b=s.lim(), draw26=sum(s.draw(j) for j in range(s.n)),
    tm21b=json.loads(open(os.path.join(rdir21, "telemetry.json")).read()),
))
run(sim)
del os.environ["BASE_W"]
del os.environ["MIN_W"]
del os.environ["MAX_W"]
case("sub-100 W actual-draw budgeting (43 W -> 45 W base): boosts 4 borrowers to 275 W with 0 jitter writes",
     snap["p21a"] == [275 if i in S0 else 100 for i in range(8)]
     and snap["w17"] == snap["w10"]
     and snap["tm21a"]["live"]["sum_budget_w"] == 1280,
     f"lim={snap['p21a']} writes_10_17={snap['w17'] - snap['w10']} budget={snap['tm21a']['live']['sum_budget_w']}")
case("... and ratchets borrowers down to 235 W when sub-100 W lenders rise to 82 W (budget <= 1,280 W)",
     snap["p21b"] == [235 if i in S0 else 100 for i in range(8)]
     and snap["tm21b"]["live"]["sum_budget_w"] == 1280
     and snap["draw26"] <= 1280 + 1e-6 and sim.max_budget_sum <= 1280,
     f"lim={snap['p21b']} budget={snap['tm21b']['live']['sum_budget_w']} draw26={snap['draw26']:.1f}")

# 22. Sub-100 W sparse lender selection (BASE=160, MIN=100, MAX=300): 2 borrowers hit 300 W using only 3 idle (43 W)
#     lenders (3 x 115 W = 345 W >= 280 W needed), leaving the other 3 idle cards untouched at 160 W
os.environ["BASE_W"] = "160"
os.environ["MIN_W"] = "100"
os.environ["MAX_W"] = "300"
sim = Sim(base=160.0, t_end=16)
rdir22 = os.path.dirname(sim.state_file)
sim.load = lambda t, i: (320.0 if i in (0, 1) else 43.0) if t >= 2 else 43.0
sim.at(12, lambda s: snap.update(
    p22=s.lim(), tm22=json.loads(open(os.path.join(rdir22, "telemetry.json")).read()),
))
run(sim)
del os.environ["BASE_W"]
del os.environ["MIN_W"]
del os.environ["MAX_W"]
case("sub-100 W sparse selection: 2 borrowers reach 300 W lowering only 3 of 6 idle (43 W) cards",
     snap["p22"] == [300, 300, 100, 100, 100, 160, 160, 160]
     and snap["tm22"]["live"]["sum_budget_w"] == 1215 and sim.max_budget_sum <= 1280,
     f"lim={snap['p22']} sum_budget={snap['tm22']['live']['sum_budget_w']}")

print(f"{sum(results)} of {len(results)} passed")
sys.exit(0 if all(results) else 1)
