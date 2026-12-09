#!/usr/bin/env python3
"""
Generated-systems testbed for structural compression estimators.

A system is a set of small Boolean circuits (motif implementations) that
serve a family of tasks. Each task reads two motifs. Systems differ in how
much implementation is shared between tasks, how many structurally distinct
implementations of a motif are kept in reserve, how many identical copies
exist, whether spare implementations are recruited after damage, and
whether the spare implementations rely on the same gate types as the
primary one. Estimators are computed from structure and from single gate
lesions; outcomes are computed under different intervention families
(random multi-gate lesions and whole gate type lesions).

Only the standard library and numpy are used.
"""
import itertools
import json
import random
import sys
import zlib

import numpy as np

N_IN = 6
MASK = (1 << 64) - 1
GATES2 = {
    "AND": lambda a, b: a & b,
    "OR": lambda a, b: a | b,
    "XOR": lambda a, b: a ^ b,
    "NAND": lambda a, b: ~(a & b) & MASK,
    "NOR": lambda a, b: ~(a | b) & MASK,
}
ALL_TYPES = list(GATES2) + ["NOT"]
N_MOTIFS = 8
N_TASKS = 14
DMAX = 3
PENALTY = 4  # repair cost charged when no implementation avoids a failed type


# ----------------------------------------------------------------------
# Implementation library for two-input functions (trees of up to 3 gates)
# ----------------------------------------------------------------------
def tab2(e):
    k = e[0]
    if k == "a":
        return 0b1010
    if k == "b":
        return 0b1100
    if k == "NOT":
        return ~tab2(e[1]) & 0xF
    return GATES2[k](tab2(e[1]), tab2(e[2])) & 0xF


def types_of(e):
    if e[0] in ("a", "b"):
        return frozenset()
    s = {e[0]}
    for sub in e[1:]:
        s |= types_of(sub)
    return frozenset(s)


def enumerate_exprs(maxg=3):
    by = {0: [("a",), ("b",)]}
    seen = set(by[0])
    for k in range(1, maxg + 1):
        by[k] = []
        for e in by[k - 1]:
            if e[0] == "NOT":
                continue
            n = ("NOT", e)
            if n not in seen:
                seen.add(n)
                by[k].append(n)
        for i in range(0, k):
            j = k - 1 - i
            if i > j:
                break
            for e1 in by[i]:
                for e2 in by[j]:
                    if e1 == e2:
                        continue
                    args = tuple(sorted([e1, e2], key=repr))
                    for g in GATES2:
                        n = (g,) + args
                        if n not in seen:
                            seen.add(n)
                            by[k].append(n)
    return by


def size_of(e):
    if e[0] in ("a", "b"):
        return 0
    return 1 + sum(size_of(s) for s in e[1:])


def build_library():
    by = enumerate_exprs(3)
    impls = {}
    for k in range(1, 4):
        for e in by[k]:
            impls.setdefault(tab2(e), []).append(e)
    for t in impls:
        impls[t].sort(key=lambda e: (size_of(e), repr(e)))

    def depends(t, bit):
        return any(((t >> x) & 1) != ((t >> (x ^ bit)) & 1) for x in range(4))

    eligible = [t for t in impls if depends(t, 1) and depends(t, 2)]
    eligible.sort()
    return impls, eligible


IMPLS, ELIGIBLE = build_library()


def pick_impls(table, mode):
    """Primary implementation is the smallest. Alternates are chosen to have
    little (diverse) or much (overlap) gate type overlap with those chosen."""
    pool = IMPLS[table]
    chosen = [pool[0]]
    while len(chosen) < DMAX:
        best = None
        for e in pool:
            if e in chosen:
                continue
            ov = max(len(types_of(e) & types_of(c)) / len(types_of(e) | types_of(c))
                     for c in chosen)
            key = (ov if mode == "diverse" else -ov, size_of(e), repr(e))
            if best is None or key < best[0]:
                best = (key, e)
        if best is None:
            break
        chosen.append(best[1])
    return chosen


IMPL_CHOICE = {(t, m): pick_impls(t, m) for t in ELIGIBLE for m in ("diverse", "overlap")}


def min_size_avoiding(table, gtype):
    sizes = [size_of(e) for e in IMPLS[table] if gtype not in types_of(e)]
    return min(sizes) if sizes else None


# ----------------------------------------------------------------------
# System construction
# ----------------------------------------------------------------------
class System:
    def __init__(self):
        self.nodes = []      # (gate, ref1, ref2); ref is ('x', i) or int
        self.depth = []
        self.instances = []
        self.tasks = []      # (instance index, instance index)
        self.node_inst = []
        self.disconnected = False

    def add(self, gate, r1, r2, inst):
        d = 0
        for r in (r1, r2):
            if isinstance(r, int):
                d = max(d, self.depth[r])
        self.nodes.append((gate, r1, r2))
        self.depth.append(d + 1)
        self.node_inst.append(inst)
        return len(self.nodes) - 1


def emit(sysm, e, i, j, inst, made):
    k = e[0]
    if k == "a":
        return ("x", i)
    if k == "b":
        return ("x", j)
    if k == "NOT":
        r = emit(sysm, e[1], i, j, inst, made)
        idx = sysm.add("NOT", r, None, inst)
    else:
        r1 = emit(sysm, e[1], i, j, inst, made)
        r2 = emit(sysm, e[2], i, j, inst, made)
        idx = sysm.add(k, r1, r2, inst)
    made.append(idx)
    return idx


def build_system(s, q, u, recruit, overlap, seed, funcs=None):
    """s: probability a consumer shares the motif instance; q: probability an
    instance carries reserve implementations; u: identical copies per
    implementation; recruit: whether reserves are used after damage;
    overlap: reserves reuse the primary's gate types."""
    rng = random.Random(seed)
    mode = "overlap" if overlap else "diverse"
    motifs = []
    for _ in range(N_MOTIFS):
        t = rng.choice(funcs if funcs else ELIGIBLE)
        i, j = rng.sample(range(N_IN), 2)
        motifs.append((t, i, j))
    tasks = [tuple(rng.sample(range(N_MOTIFS), 2)) for _ in range(N_TASKS)]
    sysm = System()
    sysm.recruit = recruit
    sysm.motifs = motifs
    shared = {}

    def new_instance(m):
        t, i, j = motifs[m]
        idx = len(sysm.instances)
        impls = IMPL_CHOICE[(t, mode)]
        use = impls if rng.random() < q else impls[:1]
        inst = {"motif": m, "table": t, "copies": [], "impl_types": [types_of(e) for e in use],
                "tasks": set(), "out": []}
        sysm.instances.append(inst)
        for k, e in enumerate(use):
            for _ in range(u):
                made = []
                out = emit(sysm, e, i, j, idx, made)
                inst["copies"].append({"nodes": frozenset(made), "list": made, "impl": k})
                inst["out"].append(out)
        return idx

    for tid, pair in enumerate(tasks):
        slots = []
        for m in pair:
            if rng.random() < s:
                if m not in shared:
                    shared[m] = new_instance(m)
                inst = shared[m]
            else:
                inst = new_instance(m)
            sysm.instances[inst]["tasks"].add(tid)
            slots.append(inst)
        sysm.tasks.append(tuple(slots))
    return sysm


def random_circuit(n_nodes, seed):
    rng = random.Random(seed)
    sysm = System()
    for k in range(n_nodes):
        g = rng.choice(ALL_TYPES)
        choices = [("x", i) for i in range(N_IN)] + list(range(k))
        r1 = rng.choice(choices)
        r2 = None if g == "NOT" else rng.choice(choices)
        sysm.add(g, r1, r2, -1)
    sysm.random_control = True
    return sysm


# ----------------------------------------------------------------------
# Verification that intact implementations compute their motifs
# ----------------------------------------------------------------------
def input_table(i):
    t = 0
    for x in range(64):
        if (x >> i) & 1:
            t |= 1 << x
    return t


INP = [input_table(i) for i in range(N_IN)]


def lift(t4, i, j):
    out = 0
    for x in range(64):
        a, b = (x >> i) & 1, (x >> j) & 1
        if (t4 >> (a | (b << 1))) & 1:
            out |= 1 << x
    return out


def eval_tables(sysm):
    tabs = []
    for g, r1, r2 in sysm.nodes:
        v1 = INP[r1[1]] if isinstance(r1, tuple) else tabs[r1]
        if g == "NOT":
            tabs.append(~v1 & MASK)
        else:
            v2 = INP[r2[1]] if isinstance(r2, tuple) else tabs[r2]
            tabs.append(GATES2[g](v1, v2))
    return tabs


def verify(sysm):
    tabs = eval_tables(sysm)
    for inst in sysm.instances:
        t, i, j = sysm.motifs[inst["motif"]]
        want = lift(t, i, j)
        for out in inst["out"]:
            assert tabs[out] == want, "implementation does not compute its motif"
    return True


# ----------------------------------------------------------------------
# Damage and outcomes
# ----------------------------------------------------------------------
def functional(sysm, inst, failed):
    c = inst["copies"]
    if not sysm.recruit:
        return not (failed & c[0]["nodes"])
    return any(not (failed & x["nodes"]) for x in c)


def task_fraction(sysm, failed):
    if getattr(sysm, "disconnected", False) or getattr(sysm, "random_control", False):
        return 0.0
    ok = [functional(sysm, inst, failed) for inst in sysm.instances]
    good = sum(1 for (a, b) in sysm.tasks if ok[a] and ok[b])
    return good / len(sysm.tasks)


def random_lesion_outcome(sysm, frac, trials, rng):
    n = len(sysm.nodes)
    k = max(1, round(frac * n))
    vals = [task_fraction(sysm, set(rng.sample(range(n), k))) for _ in range(trials)]
    return float(np.mean(vals))


def type_lesion_outcomes(sysm):
    q_vals, repair, unrec = [], [], []
    for g in ALL_TYPES:
        failed = {n for n, nd in enumerate(sysm.nodes) if nd[0] == g}
        q_vals.append(task_fraction(sysm, failed))
        cost, bad = 0, 0
        for inst in sysm.instances:
            if not functional(sysm, inst, failed):
                m = min_size_avoiding(inst["table"], g)
                if m is None:
                    cost += PENALTY
                    bad += 1
                else:
                    cost += m
        repair.append(cost)
        unrec.append(bad)
    return float(np.mean(q_vals)), float(np.mean(repair)), float(np.mean(unrec))


# ----------------------------------------------------------------------
# Behavioral intervention semantics.
# A lesioned gate is stuck at output 0. A copy is correct when its output
# column equals its motif's table on all 64 inputs. Recruitment tests each
# copy against the full truth table (a specification oracle) and uses any
# correct copy. Masked faults therefore do not count as failures.
# ----------------------------------------------------------------------
def eval_tables_fault(sysm, failed):
    tabs = []
    for n, (g, r1, r2) in enumerate(sysm.nodes):
        if n in failed:
            tabs.append(0)
            continue
        v1 = INP[r1[1]] if isinstance(r1, tuple) else tabs[r1]
        if g == "NOT":
            tabs.append(~v1 & MASK)
        else:
            v2 = INP[r2[1]] if isinstance(r2, tuple) else tabs[r2]
            tabs.append(GATES2[g](v1, v2))
    return tabs


def instance_ok_b(sysm, inst, tabs):
    t, i, j = sysm.motifs[inst["motif"]]
    want = lift(t, i, j)
    outs = inst["out"] if sysm.recruit else inst["out"][:1]
    return any(tabs[o] == want for o in outs)


def task_fraction_b(sysm, failed):
    if getattr(sysm, "disconnected", False) or getattr(sysm, "random_control", False):
        return 0.0
    tabs = eval_tables_fault(sysm, failed)
    ok = [instance_ok_b(sysm, inst, tabs) for inst in sysm.instances]
    return sum(1 for (a, b) in sysm.tasks if ok[a] and ok[b]) / len(sysm.tasks)


def lesion_outcomes_b(sysm, rng):
    n = len(sysm.nodes)
    k = max(1, round(0.15 * n))
    qr = float(np.mean([task_fraction_b(sysm, set(rng.sample(range(n), k))) for _ in range(60)]))
    if not sysm.instances:
        return qr, 0.0, 0.0
    qs, reps = [], []
    for g in ALL_TYPES:
        failed = {m for m, nd in enumerate(sysm.nodes) if nd[0] == g}
        tabs = eval_tables_fault(sysm, failed)
        qs.append(task_fraction_b(sysm, failed))
        cost = 0
        for inst in sysm.instances:
            if not instance_ok_b(sysm, inst, tabs):
                m = min_size_avoiding(inst["table"], g)
                cost += PENALTY if m is None else m
        reps.append(cost)
    return qr, float(np.mean(qs)), float(np.mean(reps))


# ----------------------------------------------------------------------
# Estimators
# ----------------------------------------------------------------------
def canonical_count(sysm):
    canon, table = [], {}
    for g, r1, r2 in sysm.nodes:
        c1 = r1 if isinstance(r1, tuple) else canon[r1]
        c2 = None if r2 is None else (r2 if isinstance(r2, tuple) else canon[r2])
        key = (g, c1, c2) if g == "NOT" or repr(c1) <= repr(c2) else (g, c2, c1)
        if key not in table:
            table[key] = len(table)
        canon.append(("n", table[key]))
    return len(table)


def description_length(sysm):
    lines = []
    for idx, (g, r1, r2) in enumerate(sysm.nodes):
        def tok(r):
            if r is None:
                return "-"
            return "x%d" % r[1] if isinstance(r, tuple) else "r%d" % (idx - r)
        lines.append("%s %s %s" % (g, tok(r1), tok(r2)))
    return len(zlib.compress("\n".join(lines).encode(), 9))


def reuse_estimate(sysm):
    if getattr(sysm, "disconnected", False) or getattr(sysm, "random_control", False):
        return 1.0
    n, used = 0, set()
    for (a, b) in sysm.tasks:
        cone = set(sysm.instances[a]["copies"][0]["nodes"]) | set(sysm.instances[b]["copies"][0]["nodes"])
        n += len(cone)
        used |= cone
    return n / len(used)


def degeneracy_estimates(sysm):
    if getattr(sysm, "random_control", False):
        return 1.0, 0.0
    counts, support = [], []
    for (a, b) in sysm.tasks:
        for i in (a, b):
            ts = sysm.instances[i]["impl_types"]
            counts.append(len(ts))
            support.append(min(sum(1 for t in ts if g not in t) for g in ALL_TYPES))
    return float(np.mean(counts)), float(np.mean(support))


def single_lesion_estimates(sysm):
    n = len(sysm.nodes)
    cr, cp = [], []
    for nd in range(n):
        failed = {nd}
        if getattr(sysm, "random_control", False) or getattr(sysm, "disconnected", False):
            cr.append(0.0)
        else:
            inst = sysm.instances[sysm.node_inst[nd]]
            if functional(sysm, inst, failed):
                cr.append(1.0)
            else:
                hurt = len(inst["tasks"])
                cr.append(1.0 - hurt / len(sysm.tasks))
        # node level propagation: descendants of nd
        desc = {nd}
        for k in range(nd + 1, n):
            _, r1, r2 = sysm.nodes[k]
            if (isinstance(r1, int) and r1 in desc) or (isinstance(r2, int) and r2 in desc):
                desc.add(k)
        cp.append(len(desc) / n)
    return float(np.mean(cr)), 1.0 - float(np.mean(cp))


def measure(sysm, seed):
    rng = random.Random(seed + 777)
    n = len(sysm.nodes)
    A = canonical_count(sysm)
    Z = description_length(sysm)
    L = max(sysm.depth)
    R = reuse_estimate(sysm)
    D, Dsup = degeneracy_estimates(sysm)
    Crec, Cprop = single_lesion_estimates(sysm)
    Qr = random_lesion_outcome(sysm, 0.15, 60, rng)
    Qt, Rep, Unrec = type_lesion_outcomes(sysm) if sysm.instances else (0.0, 0.0, 0.0)
    Qrb, Qtb, Repb = lesion_outcomes_b(sysm, random.Random(seed + 888)) if sysm.instances else (0.0, 0.0, 0.0)
    P = n / L
    E1 = A * Crec / (R * P * D)
    E13 = A * Crec / (R * P * D) ** (1 / 3)
    return dict(N=n, A=A, Z=Z, L=L, P=P, R=R, D=D, Dsup=Dsup, Crec=Crec, Cprop=Cprop,
                E1=E1, E13=E13, Qrand=Qr, Qtype=Qt, Repair=Rep, Unrec=Unrec,
                QrandB=Qrb, QtypeB=Qtb, RepairB=Repb)


# ----------------------------------------------------------------------
# Canonical comparisons
# ----------------------------------------------------------------------
CANON = [
    ("shared, no reserve", dict(s=1, q=0, u=1, recruit=True, overlap=False)),
    ("private copies", dict(s=0, q=0, u=1, recruit=True, overlap=False)),
    ("private, identical duplicate", dict(s=0, q=0, u=2, recruit=True, overlap=False)),
    ("shared, identical duplicate", dict(s=1, q=0, u=2, recruit=True, overlap=False)),
    ("shared, diverse reserve", dict(s=1, q=1, u=1, recruit=True, overlap=False)),
    ("shared, overlapping reserve", dict(s=1, q=1, u=1, recruit=True, overlap=True)),
    ("shared, diverse reserve, not recruited", dict(s=1, q=1, u=1, recruit=False, overlap=False)),
    ("private, diverse reserve", dict(s=0, q=1, u=1, recruit=True, overlap=False)),
]


def run_canonical(seeds):
    rows = {}
    for name, p in CANON:
        acc = []
        for sd in seeds:
            sysm = build_system(p["s"], p["q"], p["u"], p["recruit"], p["overlap"], sd)
            if sd == seeds[0]:
                verify(sysm)
            acc.append(measure(sysm, sd))
        rows[name] = {k: float(np.mean([a[k] for a in acc])) for k in acc[0]}
    # controls matched to the size of the diverse reserve system
    acc_r, acc_d = [], []
    for sd in seeds:
        ref = build_system(1, 1, 1, True, False, sd)
        acc_r.append(measure(random_circuit(len(ref.nodes), sd), sd))
        ref.disconnected = True
        acc_d.append(measure(ref, sd))
    rows["random circuit, matched size"] = {k: float(np.mean([a[k] for a in acc_r])) for k in acc_r[0]}
    rows["disconnected, matched structure"] = {k: float(np.mean([a[k] for a in acc_d])) for k in acc_d[0]}
    return rows


# ----------------------------------------------------------------------
# Population analysis
# ----------------------------------------------------------------------
def sample_population(n, seed):
    rng = random.Random(seed)
    data = []
    for k in range(n):
        p = dict(s=rng.random(), q=rng.random(), u=rng.choice([1, 2, 3]),
                 recruit=rng.random() < 0.7, overlap=rng.random() < 0.5)
        sd = rng.randrange(10 ** 9)
        sysm = build_system(p["s"], p["q"], p["u"], p["recruit"], p["overlap"], sd)
        m = measure(sysm, sd)
        m.update(recruit=float(p["recruit"]), overlap=float(p["overlap"]), u=float(p["u"]))
        data.append(m)
    return data


def ranks(x):
    x = np.asarray(x, float)
    u, inv, cnt = np.unique(x, return_inverse=True, return_counts=True)
    cum = np.cumsum(cnt)
    avg = cum - (cnt - 1) / 2.0
    return avg[inv]


def spearman(x, y):
    rx, ry = ranks(x), ranks(y)
    if rx.std() == 0 or ry.std() == 0:
        return float("nan")
    return float(np.corrcoef(rx, ry)[0, 1])


def cv_r2(X, y, reps=20, folds=5, seed=0):
    rng = np.random.default_rng(seed)
    n = len(y)
    scores = []
    for _ in range(reps):
        idx = rng.permutation(n)
        parts = np.array_split(idx, folds)
        pred = np.zeros(n)
        for f in range(folds):
            te = parts[f]
            tr = np.concatenate([parts[g] for g in range(folds) if g != f])
            mu, sd = X[tr].mean(0), X[tr].std(0)
            sd[sd == 0] = 1.0
            Xtr = np.column_stack([np.ones(len(tr)), (X[tr] - mu) / sd])
            Xte = np.column_stack([np.ones(len(te)), (X[te] - mu) / sd])
            beta, *_ = np.linalg.lstsq(Xtr, y[tr], rcond=None)
            pred[te] = Xte @ beta
        scores.append(1 - ((y - pred) ** 2).sum() / ((y - y.mean()) ** 2).sum())
    return float(np.mean(scores)), float(np.std(scores))


FEATURE_SETS = {
    "size only (N)": ["N"],
    "size, description length, depth": ["N", "Z", "L"],
    "assembly A alone": ["A"],
    "scalar E1": ["E1"],
    "scalar E1/3": ["E13"],
    "recovery coherence alone": ["Crec"],
    "baselines + propagation coherence": ["N", "Z", "L", "Cprop"],
    "structure only: baselines + R, D, Dsup": ["N", "Z", "L", "R", "D", "Dsup"],
    "baselines + R, D, recovery coherence": ["N", "Z", "L", "R", "D", "Crec"],
    "baselines + R, D, Dsup, recovery coherence": ["N", "Z", "L", "R", "D", "Dsup", "Crec"],
}
OUTCOMES = {"Qrand": "random lesion task retention", "Qtype": "type lesion task retention",
            "Repair": "type lesion repair cost"}


def run_population(n, seed):
    data = sample_population(n, seed)
    res = {"n": n}
    cols = ["N", "A", "Z", "L", "P", "R", "D", "Dsup", "Crec", "Cprop", "E1", "E13"]
    res["spearman"] = {c: {o: spearman([d[c] for d in data], [d[o] for d in data]) for o in OUTCOMES}
                       for c in cols}
    res["cv"] = {}
    for name, feats in FEATURE_SETS.items():
        X = np.array([[d[f] for f in feats] for d in data])
        res["cv"][name] = {}
        for o in OUTCOMES:
            y = np.array([d[o] for d in data])
            res["cv"][name][o] = cv_r2(X, y)
    # recruitment split: does the degeneracy count mislead without recruitment
    sub = {}
    for flag in (0.0, 1.0):
        part = [d for d in data if d["recruit"] == flag and d["D"] > 1.5]
        sub[str(int(flag))] = {
            "n": len(part),
            "spearman_D_Qtype": spearman([d["D"] for d in part], [d["Qtype"] for d in part]),
            "spearman_Dsup_Qtype": spearman([d["Dsup"] for d in part], [d["Qtype"] for d in part]),
        }
    res["recruit_split"] = sub
    # dependence among estimators
    res["corr_N_P"] = spearman([d["N"] for d in data], [d["P"] for d in data])
    res["corr_N_Cprop"] = spearman([d["N"] for d in data], [d["Cprop"] for d in data])
    res["corr_A_Z"] = spearman([d["A"] for d in data], [d["Z"] for d in data])
    res["corr_A_N"] = spearman([d["A"] for d in data], [d["N"] for d in data])
    res["corr_Z_N"] = spearman([d["Z"] for d in data], [d["N"] for d in data])
    return res


# ----------------------------------------------------------------------
# Held-out analysis with uncertainty and grouped validation
# ----------------------------------------------------------------------
BASE = "size, description length, depth"
PROFILE = "baselines + R, D, Dsup, recovery coherence"
OUTCOMES_B = {"QrandB": "random lesion retention, behavioral",
              "QtypeB": "type lesion retention, behavioral",
              "RepairB": "type lesion repair cost, behavioral"}


def _design(X, tr, te):
    mu, sd = X[tr].mean(0), X[tr].std(0)
    sd[sd == 0] = 1.0
    return (np.column_stack([np.ones(len(tr)), (X[tr] - mu) / sd]),
            np.column_stack([np.ones(len(te)), (X[te] - mu) / sd]))


def oof_random(X, y, reps=20, folds=5, seed=0):
    rng = np.random.default_rng(seed)
    n = len(y)
    acc = np.zeros(n)
    for _ in range(reps):
        parts = np.array_split(rng.permutation(n), folds)
        for f in range(folds):
            te = parts[f]
            tr = np.concatenate([parts[g] for g in range(folds) if g != f])
            Xtr, Xte = _design(X, tr, te)
            beta, *_ = np.linalg.lstsq(Xtr, y[tr], rcond=None)
            acc[te] += Xte @ beta
    return acc / reps


def oof_grouped(X, y, groups):
    pred = np.zeros(len(y))
    for g in np.unique(groups):
        te = np.where(groups == g)[0]
        tr = np.where(groups != g)[0]
        Xtr, Xte = _design(X, tr, te)
        beta, *_ = np.linalg.lstsq(Xtr, y[tr], rcond=None)
        pred[te] = Xte @ beta
    return pred


def r2_of(y, p):
    return 1 - ((y - p) ** 2).sum() / ((y - y.mean()) ** 2).sum()


def boot(y, preds, idxs):
    """preds: dict name -> out-of-fold predictions. Returns point values and
    95 percent bootstrap intervals over systems, including the paired
    difference between the profile and the baseline set."""
    out = {}
    for name, p in preds.items():
        vals = np.array([r2_of(y[i], p[i]) for i in idxs])
        out[name] = [float(r2_of(y, p)), float(np.percentile(vals, 2.5)), float(np.percentile(vals, 97.5))]
    d = np.array([r2_of(y[i], preds[PROFILE][i]) - r2_of(y[i], preds[BASE][i]) for i in idxs])
    out["profile_minus_baseline"] = [float(r2_of(y, preds[PROFILE]) - r2_of(y, preds[BASE])),
                                     float(np.percentile(d, 2.5)), float(np.percentile(d, 97.5))]
    return out


def evaluate(data, outcomes, splitter, nboot=1000, seed=7):
    """splitter(X, y) -> out-of-fold predictions."""
    rng = np.random.default_rng(seed)
    n = len(data)
    idxs = [rng.integers(0, n, n) for _ in range(nboot)]
    res = {}
    for o in outcomes:
        y = np.array([d[o] for d in data])
        preds = {name: splitter(np.array([[d[f] for f in feats] for d in data]), y)
                 for name, feats in FEATURE_SETS.items()}
        res[o] = boot(y, preds, idxs)
    return res


def sample_family_population(n, seed):
    """Systems whose motif functions come from one of two disjoint halves of
    the eligible functions (alternating in sorted truth table order)."""
    rng = random.Random(seed)
    data = []
    for k in range(n):
        fam = rng.randrange(2)
        p = dict(s=rng.random(), q=rng.random(), u=rng.choice([1, 2, 3]),
                 recruit=rng.random() < 0.7, overlap=rng.random() < 0.5)
        sd = rng.randrange(10 ** 9)
        sysm = build_system(p["s"], p["q"], p["u"], p["recruit"], p["overlap"], sd,
                            funcs=ELIGIBLE[fam::2])
        m = measure(sysm, sd)
        m.update(fam=float(fam), recruit=float(p["recruit"]), overlap=float(p["overlap"]), u=float(p["u"]))
        data.append(m)
    return data


def run_extended(n, seed):
    out = {}
    data = sample_population(n, seed)   # identical to the population of run_population
    allout = list(OUTCOMES) + list(OUTCOMES_B)
    # random folds with bootstrap intervals over systems
    out["random_folds"] = evaluate(data, allout, lambda X, y: oof_random(X, y))
    # leave one design configuration out (copies x recruitment x overlap)
    groups = np.array([int(d["u"]) * 4 + int(d["recruit"]) * 2 + int(d["overlap"]) for d in data])
    out["leave_config_out"] = evaluate(data, allout, lambda X, y: oof_grouped(X, y, groups))
    out["n_config_groups"] = int(len(np.unique(groups)))
    # motif function families held out
    fam = sample_family_population(n, seed + 1)
    fg = np.array([int(d["fam"]) for d in fam])
    out["leave_family_out"] = evaluate(fam, allout, lambda X, y: oof_grouped(X, y, fg))
    # semantics comparison on the primary population
    out["semantics"] = {k: float(np.mean([d[k] for d in data])) for k in
                        ["Qrand", "QrandB", "Qtype", "QtypeB", "Repair", "RepairB"]}
    out["semantics_by_recruit"] = {
        str(int(f)): {k: float(np.mean([d[k] for d in data if d["recruit"] == f])) for k in
                      ["Qrand", "QrandB", "Qtype", "QtypeB", "Repair", "RepairB"]} for f in (0.0, 1.0)}
    out["spearman_behavioral"] = {c: {o: spearman([d[c] for d in data], [d[o] for d in data])
                                      for o in OUTCOMES_B} for c in ["N", "A", "Z", "L", "R", "D", "Dsup", "Crec", "Cprop", "E1", "E13"]}
    out["dsup_zero_fraction"] = float(np.mean([d["Dsup"] == 0 for d in data]))
    return out


if __name__ == "__main__":
    n_pop = int(sys.argv[1]) if len(sys.argv) > 1 else 1200
    out = {"library": {"eligible_functions": len(ELIGIBLE),
                       "implementations": {str(t): len(IMPLS[t]) for t in ELIGIBLE}}}
    out["canonical"] = run_canonical(list(range(100, 140)))
    pop_seed = int(sys.argv[3]) if len(sys.argv) > 3 else 2026
    out["population"] = run_population(n_pop, pop_seed)
    out["extended"] = run_extended(n_pop, pop_seed)
    with open(sys.argv[2] if len(sys.argv) > 2 else "results.json", "w") as fh:
        json.dump(out, fh, indent=1)
    print("done")
