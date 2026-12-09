#!/usr/bin/env python
"""Why is this recording misclassified?  (read-only: touches neither the app, the model nor the training data)

Runs new CSV recording(s) through exactly the pipeline of the real-time app / training script
(cycle detection -> segmentation -> level-crossing encoding -> SNN) and shows

  1. what the model sees: cycles, segments, and the probability of every class for EVERY segment,
  2. how the recording compares with the training recordings of each class at the same gate voltage
     (baseline, spike amplitude, spike period, number of cycles, sampling rate) -- independent of the network,
  3. a PNG with the traces (cycles and segments marked) and, with --train-data, an amplitude-vs-period map.

Examples (run from the project root, next to classifier.py / snn_model/):
    python diagnose_sample.py data/auto/20261128_080528 --true-label SA
    python diagnose_sample.py "new/SA_0_4V.csv" "new/SA_0_5V.csv" --train-data PCB_LIF_source/train-spiking
The bias of every file is read from its name like in training ("..._0_4V.csv" or "auto 0.4V.csv"); use --bias to force it.
"""
from __future__ import annotations

import argparse
import re
import time
from pathlib import Path

import numpy as np
import pandas as pd
import torch
from scipy.signal import medfilt

try:
    from snn_model import SNNClassifier          # snn_model/ package
except ImportError:
    from classifier import SNNClassifier         # classifier.py next to the app

TIME_COLUMN, VOLTAGE_COLUMN, VOLTAGE_SCALE = "Time (s)", "Channel 2 (mV)", 1e-3      # as in the training script
BIAS_RE = re.compile(r"(\d+(?:[._]\d+)?)\s*V", re.I)
BIAS_TOL = 0.05                                    # training files within +-0.05 V count as "same bias"


def norm(s: str) -> str:
    return "".join(ch for ch in s.lower() if ch.isalnum())


# ---------------------------------------------------------------------------------------- reading + analysis
def read_csv_trace(path: Path, clf: SNNClassifier):
    cols = pd.read_csv(path, nrows=0).columns
    missing = [c for c in (TIME_COLUMN, VOLTAGE_COLUMN) if c not in cols]
    if missing:
        raise ValueError(f"missing column(s) {missing}")
    d = pd.read_csv(path, usecols=[TIME_COLUMN, VOLTAGE_COLUMN]).apply(pd.to_numeric, errors="coerce").dropna()
    return clf.clean_trace(d[TIME_COLUMN].to_numpy(float), d[VOLTAGE_COLUMN].to_numpy(float) * VOLTAGE_SCALE)


def file_bias(path: Path, forced: float | None):
    if forced is not None:
        return forced
    hits = BIAS_RE.findall(path.stem)
    return float(hits[-1].replace("_", ".")) if hits else None


def trace_features(clf, t, v, cycles):
    """Baseline / peak level (V), median spike amplitude (mV) and period (s), cycles, sampling rate."""
    dt = float(np.median(np.diff(t)))
    smooth = medfilt(v, kernel_size=max(3, 2 * int(round(0.03 / dt)) + 1))      # same smoothing as detect_cycles
    n = len(t)
    core = smooth[int(clf.edge * n): int((1 - clf.edge) * n)]
    core = core if len(core) > 10 else smooth
    amps, periods = [], []
    for c in cycles:
        i0 = int(np.searchsorted(t, t[0] + c["start_s"]))
        i1 = min(n - 1, int(np.searchsorted(t, t[0] + c["end_s"])))
        amps.append(smooth[i0:i1 + 1].max() - (smooth[i0] + smooth[i1]) / 2)
        periods.append(c["end_s"] - c["start_s"])
    return {"fs_Hz": 1 / dt, "duration_s": float(t[-1] - t[0]),
            "baseline_V": float(np.percentile(core, 10)), "peak_V": float(np.percentile(core, 90)),
            "n_cycles": len(cycles),
            "amp_mV": float(np.median(amps) * 1000) if amps else np.nan,
            "period_s": float(np.median(periods)) if periods else np.nan}


def analyse(clf, t, v, bias, infer=True):
    cycles = clf.detect_cycles(t, v)
    segs, note = clf.make_segments(t, cycles)
    out = {"cycles": cycles, "segs": segs, "note": note, "feat": trace_features(clf, t, v, cycles), "probs": None}
    if infer and segs:
        r, c = zip(*(clf.encode_segment(t, v, t[0] + s["start_s"], t[0] + s["end_s"], bias) for s in segs))
        with torch.no_grad():
            out["probs"] = torch.softmax(clf.net(torch.tensor(np.stack(c)), torch.tensor(np.stack(r))), 1).numpy()
    return out


def scan_training(clf, root: Path):
    """Features of every training recording (class = folder name), without running the network."""
    rows = []
    for cdir in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith((".", "_"))):
        files = sorted(cdir.rglob("*.csv"))
        print(f"  scanning {cdir.name}: {len(files)} files", flush=True)
        for path in files:
            bias = file_bias(path, None)
            if bias is None or not 0 <= bias <= 1.2:
                continue
            try:
                t, v = read_csv_trace(path, clf)
            except Exception:                                    # noqa: BLE001
                continue
            a = analyse(clf, t, v, bias, infer=False)
            rows.append({"class": cdir.name, "file": str(path), "bias_V": bias, "n_segments": len(a["segs"]), **a["feat"]})
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------------------- comparison with training
FEATS = [("baseline_V", "baseline V", 3), ("amp_mV", "amplitude mV", 0), ("period_s", "period s", 2),
         ("n_cycles", "cycles", 0), ("fs_Hz", "fs Hz", 1)]


def spread(x: np.ndarray) -> str:
    x = x[np.isfinite(x)]
    return "      –      " if len(x) == 0 else f"{np.median(x):.3g} [{np.percentile(x, 10):.3g}–{np.percentile(x, 90):.3g}]"


def class_distance(feat, g: pd.DataFrame) -> float:
    """Heuristic distance of the sample to a class (baseline, amplitude, log period): root-mean-square of
    robust z-scores around the class median. Only meaningful for firing samples; NaN otherwise."""
    z = []
    for key, tf in (("baseline_V", lambda x: x), ("amp_mV", lambda x: x), ("period_s", np.log)):
        ref, x = g[key].dropna().to_numpy(float), feat[key]
        if len(ref) < 2 or not np.isfinite(x):
            continue
        ref = tf(ref); x = tf(x)
        mad = 1.4826 * np.median(np.abs(ref - np.median(ref)))
        z.append((x - np.median(ref)) / max(mad, 0.05 * abs(np.median(ref)), 1e-3))
    return float(np.sqrt(np.mean(np.square(z)))) if z else np.nan


def print_reference(name, bias, feat, ref):
    sub = ref[(ref.bias_V - bias).abs() <= BIAS_TOL]
    print(f"\n  Training recordings at {bias:.1f} V  (median [10–90 %])")
    print(f"  {'class':<22}{'files':>6}{'firing':>7}  " + "".join(f"{lab:>20}" for _, lab, _ in FEATS))
    dists = {}
    for cls, g in sub.groupby("class"):
        firing = int((g.n_cycles >= 3).sum())
        print(f"  {cls:<22}{len(g):>6}{firing:>7}  " + "".join(f"{spread(g[k].to_numpy(float)):>20}" for k, _, _ in FEATS))
        dists[cls] = class_distance(feat, g[g.n_cycles >= 3]) if feat["n_cycles"] >= 3 else np.nan
    print(f"  {'THIS SAMPLE':<22}{'':>6}{'':>7}  " + "".join(
        f"{(f'{feat[k]:.{d}f}' if np.isfinite(feat[k]) else '–'):>20}" for k, _, d in FEATS))
    ok = {c: d for c, d in dists.items() if np.isfinite(d)}
    if ok:
        print("  feature-space distance (0 = typical of the class): " +
              ", ".join(f"{c} {d:.1f}" for c, d in sorted(ok.items(), key=lambda kv: kv[1])))
    elif feat["n_cycles"] < 3:
        print("  no spiking detected in this recording (distance not computed)")
    return sub


# ---------------------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("sample", nargs="+", type=Path, help="CSV file(s) and/or folder(s) of the recording to diagnose")
    ap.add_argument("--model", type=Path, default=Path("snn_model/model.pt"))
    ap.add_argument("--train-data", type=Path, default=None, help="training dataset folder (class sub-folders) for the comparison")
    ap.add_argument("--true-label", default=None, help="the class the sample really belongs to (e.g. SA)")
    ap.add_argument("--bias", type=float, default=None, help="force the gate voltage (V) instead of reading it from the file names")
    ap.add_argument("--out", type=Path, default=None, help="output folder (default: diagnose_out/<time>)")
    args = ap.parse_args()

    clf = SNNClassifier(args.model)
    labels = clf.labels
    out = args.out or Path("diagnose_out") / time.strftime("%Y%m%d_%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    true_idx = None
    if args.true_label:
        match = [i for i, l in enumerate(labels) if norm(l) == norm(args.true_label) or
                 norm(l).startswith(norm(args.true_label)) or norm(args.true_label).startswith(norm(l))]
        if len(match) != 1:
            raise SystemExit(f"--true-label {args.true_label!r} does not match exactly one of the model labels {labels}")
        true_idx = match[0]

    files = []
    for p in args.sample:
        files += sorted(p.rglob("*.csv")) if p.is_dir() else [p]
    ref = None
    if args.train_data:
        print(f"Reading training recordings from {args.train_data} ...")
        ref = scan_training(clf, args.train_data)
        print(f"  {len(ref)} training files; median sampling rate {ref.fs_Hz.median():.1f} Hz\n")

    seg_rows, file_rows, all_probs, shown = [], [], [], []
    for path in files:
        bias = file_bias(path, args.bias)
        print("=" * 100 + f"\n{path.name}")
        if bias is None:
            print("  skipped: no bias like '0_4V' in the file name (use --bias)"); continue
        try:
            t, v = read_csv_trace(path, clf)
        except Exception as err:                                           # noqa: BLE001
            print(f"  skipped: {err}"); continue
        a = analyse(clf, t, v, bias)
        f = a["feat"]
        print(f"  bias {bias:.1f} V   {f['duration_s']:.1f} s at {f['fs_Hz']:.1f} Hz   baseline {f['baseline_V']:.3f} V   "
              f"peak {f['peak_V']:.3f} V   cycles {f['n_cycles']}   segments {len(a['segs'])}"
              + (f"   ({a['note']})" if a["note"] else ""))
        if a["probs"] is not None:
            print(f"  {'segment':<22}" + "".join(f"{l[:12]:>14}" for l in labels) + "   verdict")
            for i, (s, p) in enumerate(zip(a["segs"], a["probs"])):
                print(f"  {i + 1:>2}  {s['start_s']:5.1f}–{s['end_s']:5.1f} s      " + "".join(f"{x:>14.2f}" for x in p)
                      + f"   {labels[int(p.argmax())]}")
                seg_rows.append({"file": path.name, "bias_V": bias, "segment": i + 1, "start_s": s["start_s"],
                                 "end_s": s["end_s"], **{l: float(x) for l, x in zip(labels, p)}})
            all_probs.append(a["probs"])
        file_rows.append({"file": path.name, "bias_V": bias, "n_segments": len(a["segs"]), **f})
        if ref is not None:
            print_reference(path.name, bias, f, ref)
        shown.append((path, bias, t, v, a))

    print("\n" + "=" * 100)
    if not all_probs:
        print("RESULT: no usable segment in any file – the app would say 'No usable data'. See the notes above "
              "(too few cycles / too short / no bias in the name).")
    else:
        probs = np.concatenate(all_probs)
        mean = probs.mean(0)
        votes = np.bincount(probs.argmax(1), minlength=len(labels))
        print(f"RESULT (what the app reports): mean over {len(probs)} segments")
        for i in np.argsort(-mean):
            print(f"  {labels[i]:<24}{mean[i]:6.1%}   ({votes[i]} of {len(probs)} segments vote for it)")
        if true_idx is not None:
            rank = int((mean > mean[true_idx]).sum()) + 1
            print(f"\nTrue class {labels[true_idx]}: probability {mean[true_idx]:.1%}, rank {rank} of {len(labels)} -> "
                  + ("CORRECT" if rank == 1 else "WRONG"))
            print(f"  segments voting for the true class: {votes[true_idx]} of {len(probs)}")
    pd.DataFrame(seg_rows).to_csv(out / "segments.csv", index=False)
    pd.DataFrame(file_rows).to_csv(out / "files.csv", index=False)

    # ---------------- figures
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    if shown:
        fig, axes = plt.subplots(len(shown), 1, figsize=(11, 2.6 * len(shown)), squeeze=False)
        for ax, (path, bias, t, v, a) in zip(axes[:, 0], shown):
            ax.plot(t - t[0], v, lw=1, color="#4A90C2")
            for s in a["segs"]:
                ax.axvspan(s["start_s"], s["end_s"], color="#B39DDB", alpha=0.25)
            if a["cycles"]:
                ax.plot([c["start_s"] for c in a["cycles"]], np.interp([t[0] + c["start_s"] for c in a["cycles"]], t, v),
                        "o", color="#E5546E", ms=5)
            verdict = ""
            if a["probs"] is not None:
                m = a["probs"].mean(0)
                verdict = f"  →  {labels[int(m.argmax())]} ({m.max():.0%})"
            ax.set_title(f"{path.name}  ({bias:.1f} V){verdict}", fontsize=10)
            ax.set_ylabel("VD (V)")
        axes[-1, 0].set_xlabel("time (s)  –  purple: segments given to the SNN, red: detected cycles")
        fig.tight_layout(); fig.savefig(out / "traces.png", dpi=130); plt.close(fig)
    if ref is not None and shown:
        biases = sorted({round(b, 1) for _, b, *_ in shown})[:3]
        fig, axes = plt.subplots(1, len(biases), figsize=(5 * len(biases), 4.2), squeeze=False)
        for ax, b in zip(axes[0], biases):
            sub = ref[((ref.bias_V - b).abs() <= BIAS_TOL) & ref.amp_mV.notna()]
            for cls, g in sub.groupby("class"):
                ax.scatter(g.period_s, g.amp_mV, s=26, alpha=0.7, label=cls)
            for path, bias, t, v, a in shown:
                if round(bias, 1) == b and np.isfinite(a["feat"]["amp_mV"]):
                    ax.scatter(a["feat"]["period_s"], a["feat"]["amp_mV"], marker="*", s=260, c="k", zorder=5)
            ax.set_xscale("log"); ax.set_title(f"{b:.1f} V  (★ = sample)"); ax.set_xlabel("median period (s)")
            ax.set_ylabel("median amplitude (mV)"); ax.legend(fontsize=8)
        fig.tight_layout(); fig.savefig(out / "feature_map.png", dpi=130); plt.close(fig)
    print(f"\nSaved to {out}/  (segments.csv, files.csv" + (", traces.png" if shown else "")
          + (", feature_map.png)" if ref is not None and shown else ")"))


if __name__ == "__main__":
    main()