"""Prediction tab for main-24h.py: acquire at several gate voltages, then classify with snn_model/model.pt.

Flow (design taken from oect_app_predict.py, rebuilt without its config/features modules):
  1. "Auto acquire": for every step the drain-current and gate DAC codes you typed are streamed to the
     board exactly like "Start Loop" with constant CH1/CH2 values, VD (CH2) is recorded for the step
     length and saved to data/auto/<time>/auto <Vg>V.csv (same columns as the training files).
  2. "Start classification": the SNN classifies every segment of every step; the cards show the mean
     probability and a frame runs over them and stops on the winner.
The DAC codes are raw numbers, never converted: nothing is sent until you have typed them in.
"""
from __future__ import annotations

import torch  # noqa: F401  (must be imported before PyQt5 on Windows, otherwise c10.dll fails: WinError 1114)

import asyncio
import csv
import datetime as dt
import json
import re
import shutil
import sys
import time
from collections import deque
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PyQt5.QtCore import QEvent, QObject, QProcess, Qt, QTimer
from PyQt5.QtGui import QFont, QKeySequence, QPixmap
from PyQt5.QtWidgets import (QApplication, QComboBox, QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
                             QPlainTextEdit, QProgressBar, QPushButton, QShortcut, QVBoxLayout, QWidget)

from classifier import NoUsableData, SNNClassifier

HERE = Path(__file__).resolve().parent
MODEL_PATH = HERE / "snn_model" / "model.pt"
ASSETS = HERE / "assets"
SAVE_DIR = HERE / "data" / "auto"

# ---- learning from new samples: the training script and its dataset   <-- check these paths
TRAIN_SCRIPT = HERE / "13-train_bacteria_snn.py"
TRAIN_DATA_DIR = HERE / "PCB_LIF_source" / "train-spiking"     # <class>/<date>/<file>_0_4V.csv, as DATASET_DIR in the script
TRAIN_OUT_DIR = HERE / "PCB_LIF_source" / "output"             # <run name>/model.pt, as OUTPUT_DIR in the script
TRAIN_EPOCHS = 160                                             # the script's default
GATE_TOL_V = 0.05          # max. difference between the measured gate voltage (CH3) and the Vg label of a step

# ---- board protocol (as in the reference app's config.py; marked "confirm" there)  <-- confirm
AUTO_START_CMD = b"\x02"        # command characteristic: "02: inject current" (main-24h.py)
CURRENT_CHANNEL = 2             # which constant box / packet half sets the drain current (1 or 2)
GATE_CHANNEL = 1                # which one sets the gate voltage (1 or 2)

DEFAULT_VGS = ("0.4", "0.5", "0.6")   # bias of each step: this is the label the model gets, not a DAC value
DEFAULT_DURATION_S = "15"
DISPLAY_S = 60.0                      # seconds of VD shown while idle
TILE_W, TILE_H = 190, 180

# card key -> (picture candidates in assets/ (first that exists), short name, display text, bar colour)
CLASS_INFO = {
    "sa":       (("SA",),                  "SA",       "<i>Staphylococcus aureus</i>",  "#F2B35E"),
    "pa":       (("PA",),                  "PA",       "<i>Pseudomonas aeruginosa</i>", "#8BC48A"),
    "ec":       (("EC",),                  "E. coli",  "<i>Escherichia coli</i>",       "#7FB2DC"),
    "negative": (("Negative", "Abiotic"),  "Negative", "Negative for bacteria",         "#BDBDBD"),
}
CARD_ORDER = ["sa", "pa", "ec", "negative"]
ALIASES = {"ecoli": "ec", "escherichiacoli": "ec", "negativeforbacteria": "negative", "neg": "negative",
           "abiotic": "negative", "staphylococcusaureus": "sa", "pseudomonasaeruginosa": "pa"}
VGS_HTML = "<i>V</i><sub>gs</sub>"
BLUE, RED, PURPLE = "#6FA8DC", "#F2849E", "#B39DDB"


def _key(label: str) -> str:
    """Model label -> card key: 'ecoli', 'E. coli', 'EC' -> 'ec'; 'Negative for bacteria', 'abiotic' -> 'negative'."""
    k = "".join(ch for ch in label.lower() if ch.isalnum())
    return ALIASES.get(k, k)


def _info(label: str):
    return CLASS_INFO.get(_key(label), ((label,), label, label, "#9E9E9E"))


class PredictionTab(QWidget):
    def __init__(self, host):
        """host: the BLEApp window (gives access to the BLE worker, the CH1/CH2 boxes and the log)."""
        super().__init__(host)
        self.host = host
        self.clf = None
        self.disp_t, self.disp_v = deque(maxlen=6000), deque(maxlen=6000)
        self.vg_hist = deque(maxlen=5)
        self.view, self.t_origin, self.y_range = "live", None, None   # "live" | "acq" | "frozen"
        self.steps, self.rec = [], []          # planned steps [(vg, gate_code)], recorded data per step
        self.step_i, self.cur_code, self.duration = None, 0, 15.0
        self.acq_done, self.markers = False, []
        self.presenting, self._hidden = False, []
        self.active, self.label_of = [], {}
        self.saved_to_train, self.training, self.new_model, self.proc = False, False, None, None
        self.gate_problem = ""
        self._build()
        self.load_model()
        self.step_timer = QTimer(self)
        self.step_timer.setSingleShot(True)
        self.step_timer.timeout.connect(self._next_step)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(100)
        QShortcut(QKeySequence("F11"), host, self.toggle_present)
        QShortcut(QKeySequence("Esc"), host, lambda: self.presenting and self.toggle_present())
        host.installEventFilter(self)          # keep the tab widget full size in full-screen mode
        QApplication.instance().aboutToQuit.connect(self._kill_training)

    # ------------------------------------------------------------------------------ layout
    def _build(self):
        big, mid = QFont(), QFont()
        big.setPointSize(16); big.setBold(True)
        mid.setPointSize(11)
        root = QVBoxLayout(self)

        head = QHBoxLayout()
        titles = QVBoxLayout()
        heading = QLabel("Urinary Bacteria Identification")
        heading.setFont(big)
        self.title = QLabel("")
        self.title.setFont(mid)
        titles.addWidget(heading); titles.addWidget(self.title)
        head.addLayout(titles); head.addStretch(1)
        for name in ("logo_idmxs.png", "logo_ntu.png"):
            lab = QLabel()
            lab.setFixedSize(240, 90)
            lab.setAlignment(Qt.AlignCenter)
            pm = QPixmap(str(ASSETS / name))
            if pm.isNull():
                lab.setText(name); lab.setStyleSheet("color: #999; border: 1px dashed #bbb;")
            else:
                lab.setPixmap(pm.scaled(240, 90, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            head.addWidget(lab)
        root.addLayout(head)

        self.status = QLabel("Waiting for data…")
        self.status.setFont(mid)
        root.addWidget(self.status)

        # white plot, soft-blue trace
        self.p_trace = pg.PlotWidget()
        self.p_trace.setBackground("w")
        for ax in ("left", "bottom"):
            self.p_trace.getAxis(ax).setPen(pg.mkPen("#9E9E9E"))
            self.p_trace.getAxis(ax).setTextPen(pg.mkPen("#424242"))
        style = {"color": "#424242", "font-size": "12pt"}
        self.p_trace.setLabel("left", "<i>V</i><sub>ds</sub> (CH2)", units="V", **style)
        self.p_trace.setLabel("bottom", "Time", units="s", **style)
        self.p_trace.showGrid(x=True, y=True, alpha=0.15)
        self.p_trace.disableAutoRange()
        self.c_trace = self.p_trace.plot(pen=pg.mkPen(BLUE, width=2.2), antialias=False)
        self.c_cycles = self.p_trace.plot(pen=None, symbol="o", symbolSize=9, symbolBrush=RED,
                                          symbolPen=pg.mkPen("w", width=1))
        self.banner = pg.TextItem("", color="#2E9E6A", anchor=(0.5, 0.5), fill=pg.mkBrush(255, 255, 255, 225),
                                  border=pg.mkPen("#4CAF84", width=2))
        self.banner.setFont(QFont("Arial", 26, QFont.Bold))
        self.p_trace.addItem(self.banner, ignoreBounds=True)
        root.addWidget(self.p_trace, 5)

        # acquisition settings: raw DAC codes, typed by the user (nothing is converted or assumed)
        grid = QGridLayout()
        self.vg_edits, self.code_edits = [], []
        grid.addWidget(QLabel("Step"), 0, 0)
        grid.addWidget(QLabel(f"{VGS_HTML} (V) - bias given to the model"), 1, 0)
        grid.addWidget(QLabel("Gate DAC code (empty = skip step)"), 2, 0)
        for i, vg in enumerate(DEFAULT_VGS):
            grid.addWidget(QLabel(str(i + 1)), 0, i + 1, Qt.AlignCenter)
            e1, e2 = QLineEdit(vg), QLineEdit()
            e2.setPlaceholderText("code")
            self.vg_edits.append(e1); self.code_edits.append(e2)
            grid.addWidget(e1, 1, i + 1); grid.addWidget(e2, 2, i + 1)
        grid.addWidget(QLabel("Drain-current DAC code"), 0, 4)
        self.current_edit = QLineEdit()
        self.current_edit.setPlaceholderText("code")
        grid.addWidget(self.current_edit, 1, 4)
        grid.addWidget(QLabel("Seconds per step"), 2, 4)
        self.duration_edit = QLineEdit(DEFAULT_DURATION_S)
        grid.addWidget(self.duration_edit, 2, 5)
        for lab in self.findChildren(QLabel):
            lab.setTextFormat(Qt.RichText)
        root.addLayout(grid)

        ctl = QHBoxLayout()
        self.acq_btn = QPushButton("Auto acquire")
        self.start_btn = QPushButton("Start classification")
        self.present_btn = QPushButton("Full screen")
        for b in (self.acq_btn, self.start_btn, self.present_btn):
            b.setMinimumHeight(36); b.setFont(mid)
        self.acq_btn.clicked.connect(self.toggle_acquisition)
        self.start_btn.clicked.connect(self.start_classification)
        self.present_btn.clicked.connect(self.toggle_present)
        ctl.addWidget(self.acq_btn); ctl.addStretch(1); ctl.addWidget(self.present_btn); ctl.addWidget(self.start_btn)
        root.addLayout(ctl)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setMinimumHeight(26)
        root.addWidget(self.progress)
        self.progress_text = QLabel("Type the DAC codes, press “Auto acquire”; when the data are complete "
                                    "press “Start classification”.")
        self.progress_text.setFont(mid)
        root.addWidget(self.progress_text)
        self.result = QLabel("")
        self.result.setFont(big)
        self.result.setAlignment(Qt.AlignCenter)
        root.addWidget(self.result)
        for lab in (self.title, self.status, self.progress_text, self.result):
            lab.setTextFormat(Qt.RichText)

        self.cards_row = QHBoxLayout()
        root.addLayout(self.cards_row)
        self.tiles, self.bars, self.pics = {}, {}, {}

        # ---- learn from the sample just measured: label it, add it to the training folder, retrain
        self.learn_panel = QFrame(); self.learn_panel.setObjectName("learn")
        self.learn_panel.setStyleSheet("QFrame#learn { border: 1px solid #E0E0E0; border-radius: 10px; }")
        lv = QVBoxLayout(self.learn_panel)
        r1, r2 = QHBoxLayout(), QHBoxLayout()
        r1.addWidget(QLabel("<b>Learn from this sample</b> – its true class:"))
        self.class_combo = QComboBox(); self.class_combo.setMinimumWidth(240)
        self.save_train_btn = QPushButton("Save to training set")
        r1.addWidget(self.class_combo); r1.addWidget(self.save_train_btn); r1.addStretch(1)
        r2.addWidget(QLabel("Validation:"))
        self.split_combo = QComboBox()
        self.split_combo.addItem("on unseen files (strict)", "file")
        self.split_combo.addItem("on held-out segments", "segment")
        self.retrain_btn = QPushButton("Retrain model")
        self.use_model_btn = QPushButton("Use new model")
        r2.addWidget(self.split_combo); r2.addWidget(self.retrain_btn); r2.addWidget(self.use_model_btn); r2.addStretch(1)
        self.train_bar = QProgressBar(); self.train_bar.setRange(0, TRAIN_EPOCHS); self.train_bar.setMaximumHeight(14)
        self.train_bar.setTextVisible(False)
        self.train_log = QPlainTextEdit(); self.train_log.setReadOnly(True); self.train_log.setMaximumBlockCount(400)
        self.train_log.setMaximumHeight(62); self.train_log.setStyleSheet("font-family: Consolas, monospace; font-size: 9pt;")
        self.learn_text = QLabel("Measure a sample, pick its true class and save it to the training set; "
                                 "add as much data as you need, then press “Retrain model”.")
        self.learn_text.setWordWrap(True)
        for w in (r1, r2):
            lv.addLayout(w)
        lv.addWidget(self.train_bar); lv.addWidget(self.train_log); lv.addWidget(self.learn_text)
        self.train_bar.hide(); self.train_log.hide()              # only shown while / after training
        root.addWidget(self.learn_panel)
        self.save_train_btn.clicked.connect(self.save_to_training)
        self.retrain_btn.clicked.connect(self.start_retrain)
        self.use_model_btn.clicked.connect(self.use_new_model)
        self._update_learn_buttons()

    def _build_cards(self):
        """One card per class of the loaded model (SA, PA, E. coli, negative), in a fixed order."""
        mid = QFont(); mid.setPointSize(11)
        self._clear_cards()
        by_key = {_key(l): l for l in self.clf.labels}
        self.label_of = by_key
        self.order = sorted(by_key, key=lambda k: CARD_ORDER.index(k) if k in CARD_ORDER else 99)
        self.active = self.order
        self.stems = {}
        for k in self.order:
            stems, _, text, colour = _info(by_key[k])
            self.stems[k] = stems
            card = QFrame(); card.setObjectName("tile")
            lay = QVBoxLayout(card); lay.setContentsMargins(6, 6, 6, 6)
            pic = QLabel(); pic.setAlignment(Qt.AlignCenter)
            name = QLabel(text); name.setTextFormat(Qt.RichText); name.setAlignment(Qt.AlignCenter)
            name.setWordWrap(True); name.setFont(mid)
            bar = QProgressBar(); bar.setRange(0, 1000); bar.setMaximumHeight(18); bar.setFormat("–")
            bar.setStyleSheet(f"QProgressBar::chunk {{ background-color: {colour}; }} QProgressBar {{ text-align: center; }}")
            lay.addWidget(pic); lay.addWidget(name); lay.addWidget(bar)
            self.cards_row.addWidget(card)
            self.tiles[k], self.bars[k], self.pics[k] = card, bar, pic
        self.set_tile_size(TILE_W, TILE_H)
        self.highlight(None)
        self.class_combo.clear()
        self.class_combo.addItem("Select the true class…", None)
        for lab in self.clf.labels:                       # exactly the model's labels = the dataset's folder names
            short = _info(lab)[1]
            self.class_combo.addItem(short if _key(short) == _key(lab) else f"{short}  ({lab})", lab)

    def _clear_cards(self):
        while self.cards_row.count():
            w = self.cards_row.takeAt(0).widget()
            if w is not None:
                w.deleteLater()
        self.tiles, self.bars, self.pics = {}, {}, {}

    def set_tile_size(self, w, h):
        for c, pic in self.pics.items():
            pm = QPixmap()
            for stem in self.stems[c]:                    # first picture that exists in assets/
                pm = QPixmap(str(ASSETS / f"{stem}_pic.png"))
                if not pm.isNull():
                    break
            if pm.isNull():
                pic.setText(f"{self.stems[c][0]}_pic.png"); pic.setStyleSheet("color: #999;"); pic.setMinimumSize(w, h)
            else:
                pic.setPixmap(pm.scaled(w, h, Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def highlight(self, cls, final=False):
        for c, card in self.tiles.items():
            if c == cls:
                colour, width = ("#4CAF84", 5) if final else (RED, 4)
            else:
                colour, width = "#E0E0E0", 1
            card.setStyleSheet(f"QFrame#tile {{ border: {width}px solid {colour}; border-radius: 12px; "
                               f"background: white; padding: {5 - width}px; }}")

    # ------------------------------------------------------------------------------ model
    def load_model(self):
        try:
            self.clf = SNNClassifier(MODEL_PATH)
        except Exception as err:                                  # noqa: BLE001
            self.progress_text.setText(f"Could not load the model {MODEL_PATH.name} ({err})")
            self.acq_btn.setEnabled(False); self.start_btn.setEnabled(False)
            return
        self.acq_btn.setEnabled(True); self.start_btn.setEnabled(True)
        self._build_cards()
        self.title.setText("Spiking neural network (LIF), classes: " + ", ".join(_info(self.label_of[c])[1] for c in self.active))

    # ------------------------------------------------------------------------------ data in (called for every BLE packet)
    def add_sample(self, t: float, vd: float, vg: float, i_d: float = np.nan):
        """t: board clock (s); vd, vg in V (CH2, CH3); i_d as shown in the Channel-1 plot."""
        self.vg_hist.append(vg)
        if self.view != "frozen":
            if self.view == "acq":
                if self.t_origin is None:
                    self.t_origin = t
                self.disp_t.append(t - self.t_origin)
            else:
                self.disp_t.append(t)
            self.disp_v.append(vd)
        if self.step_i is not None:
            r = self.rec[self.step_i]
            r["t"].append(t); r["vd_mV"].append(vd * 1000.0); r["vg_mV"].append(vg * 1000.0); r["id"].append(i_d)

    # ------------------------------------------------------------------------------ BLE helpers
    def connected(self) -> bool:
        w = self.host.ble_worker
        return bool(w and w.client and w.client.is_connected)

    def _send(self, coro):
        asyncio.run_coroutine_threadsafe(coro, self.host.ble_worker.loop)

    # ------------------------------------------------------------------------------ acquisition
    def _read_settings(self):
        """Return (steps, current_code, duration) or raise ValueError with a message for the user."""
        def code(text, what):
            try:
                c = int(text.strip())
            except ValueError:
                raise ValueError(f"{what}: type an integer DAC code")
            if not -32768 <= c <= 65535:
                raise ValueError(f"{what}: code {c} does not fit in 16 bits")
            return c
        cur = code(self.current_edit.text(), "Drain-current DAC code")
        try:
            duration = float(self.duration_edit.text())
        except ValueError:
            raise ValueError("Seconds per step must be a number")
        if duration <= 0:
            raise ValueError("Seconds per step must be positive")
        steps = []
        for i, (ev, ec) in enumerate(zip(self.vg_edits, self.code_edits)):
            if not ec.text().strip():
                continue
            try:
                vg = float(ev.text())
            except ValueError:
                raise ValueError(f"Step {i + 1}: Vg must be a number")
            if not 0 <= round(vg * 10) <= 12:
                raise ValueError(f"Step {i + 1}: Vg must be between 0 and 1.2 V (range of the model's bias encoding)")
            steps.append((vg, code(ec.text(), f"Step {i + 1} gate DAC code")))
        if not steps:
            raise ValueError("Type at least one gate DAC code")
        return steps, cur, duration

    def toggle_acquisition(self):
        if self.step_i is not None:                               # running -> stop
            self.step_timer.stop()
            self._finish(False, "Stopped by the user.")
            return
        if self.training:
            self.progress_text.setText("The model is being retrained – wait for it to finish (or cancel it).")
            return
        if not self.connected():
            self.progress_text.setText("Not connected – press Scan first.")
            return
        try:
            steps, cur, duration = self._read_settings()
        except ValueError as err:
            self.progress_text.setText(str(err))
            return
        self.steps, self.cur_code, self.duration = steps, cur, duration
        self.rec = [{"t": [], "vd_mV": [], "vg_mV": [], "id": []} for _ in steps]
        self.acq_done, self.t_origin, self.y_range, self.view = False, None, None, "acq"
        self.saved_to_train, self.gate_problem = False, ""
        self.learn_text.setText(""); self.train_bar.hide(); self.train_log.hide()
        self.disp_t.clear(); self.disp_v.clear()
        self.c_trace.setData([], []); self.c_cycles.setData([], [])
        self.banner.setText(""); self.clear_result()
        for m in self.markers:
            self.p_trace.removeItem(m)
        self.markers = []
        self.p_trace.setXRange(0, duration * len(steps), padding=0)
        self.acq_btn.setText("Stop acquisition"); self.start_btn.setEnabled(False)
        self._update_learn_buttons()
        self.host.tabs.setCurrentWidget(self)
        # same as typing constants in the CH1/CH2 boxes and pressing "Start Loop": both channels in constant mode
        self.host.ch1_enable.setChecked(False)
        self.host.ch2_enable.setChecked(False)
        self._send(self.host.ble_worker.write_cmd_data(AUTO_START_CMD))
        self.step_i = -1
        self._next_step()

    def _next_step(self):
        self.step_i += 1
        if self.step_i >= len(self.steps):
            self._finish(True)
            return
        vg, gate = self.steps[self.step_i]
        codes = {CURRENT_CHANNEL: self.cur_code, GATE_CHANNEL: gate}
        # The board needs the packet streamed repeatedly (every "Interval (ms)"), not written once, so use the
        # app's own "Start Loop" with constant values: it keeps sending (current, gate) until stop_loop().
        self.host.stop_loop()
        self.host.ch1_value_edit.setText(str(codes[1]))
        self.host.ch2_value_edit.setText(str(codes[2]))
        try:
            self.host.start_loop()
        except (ValueError, RuntimeError) as err:                 # e.g. a non-integer in the Interval / Start / Stop boxes
            self.step_timer.stop()
            self._finish(False, f"Could not start the stream ({err}).")
            return
        line = pg.InfiniteLine(pos=self.disp_t[-1] if self.disp_t else 0.0, angle=90,
                               pen=pg.mkPen(PURPLE, width=1.5, style=Qt.DashLine),
                               label=f"{vg:.1f} V", labelOpts={"position": 0.95, "color": "#7E57C2"})
        self.p_trace.addItem(line); self.markers.append(line)
        self.host.rx_box.append(f"Auto acquire: step {self.step_i + 1}/{len(self.steps)}, bias {vg:.1f} V, "
                                f"current code {self.cur_code}, gate code {gate}, {self.duration:g} s")
        self.step_timer.start(int(self.duration * 1000))

    def _seconds(self, i):
        t = self.rec[i]["t"]
        return t[-1] - t[0] if len(t) > 1 else 0.0

    def _finish(self, ok: bool, note: str = ""):
        self.step_i = None
        self.host.stop_loop()                                     # stop streaming, like pressing "Stop Loop"
        self._draw()                                              # last samples, even if the tab was hidden meanwhile
        self.view = "frozen"
        self.acq_btn.setText("Auto acquire"); self.start_btn.setEnabled(True)
        if not ok:
            self._update_learn_buttons()
            self.progress_text.setText(f"Acquisition stopped. {note}")
            return
        short = [self.steps[i][0] for i in range(len(self.steps)) if self._seconds(i) < self.duration - 1.0]
        if short:
            self.progress_text.setText(f"Too little data at {VGS_HTML} = " + ", ".join(f"{v:.1f} V" for v in short)
                                       + " – check the Bluetooth connection and acquire again.")
            return
        folder = self.save_acquisition()
        self.acq_done = True
        self.gate_problem = self._check_gate()
        self._update_learn_buttons()
        self.banner.setColor("#C62828" if self.gate_problem else "#2E9E6A")
        self.banner.setText("  Gate voltage does not match  " if self.gate_problem else "  Data acquisition complete  ")
        self._place_banner()
        self.progress_text.setText(self.gate_problem or
                                   f"Data acquisition complete (saved to {folder}). Press “Start classification”.")

    def _check_gate(self) -> str:
        """The gate voltage is an input of the model: compare the measured gate voltage (CH3) of every step with
        the Vg label that the model will be given. Returns a message, or "" if everything matches."""
        bad = []
        for (vg, _), r in zip(self.steps, self.rec):
            measured = float(np.median(r["vg_mV"])) / 1000.0
            if abs(measured - vg) > GATE_TOL_V:
                bad.append(f"step {vg:.1f} V: measured {measured:.3f} V")
        if not bad:
            return ""
        return ("Gate voltage check failed (" + "; ".join(bad) + "). Check the gate DAC codes and the Vg labels – "
                "the data are kept in data/auto, but they are not classified or saved to the training set.")

    def _write_steps(self, folder: Path, name_of) -> list:
        """One CSV per recorded step with the training-file columns; name_of(vg) gives the file name,
        which must end with the bias like '..._0_4V.csv' (the training script reads the bias from it)."""
        folder.mkdir(parents=True, exist_ok=True)
        paths = []
        for (vg, _), r in zip(self.steps, self.rec):
            path = folder / name_of(vg)
            with open(path, "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["Time (s)", "Channel 1 (mA)", "Channel 2 (mV)", "Channel 3 (mV)"])
                t0 = r["t"][0] if r["t"] else 0.0
                w.writerows((t - t0, i, vd, vg_) for t, i, vd, vg_ in zip(r["t"], r["id"], r["vd_mV"], r["vg_mV"]))
            paths.append(path)
        return paths

    def save_acquisition(self) -> Path:
        """Every finished acquisition is kept in data/auto/<time>/auto 0.4V.csv (not part of any training set)."""
        folder = SAVE_DIR / dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        self._write_steps(folder, lambda vg: f"auto {vg:.1f}V.csv")
        return folder

    # ------------------------------------------------------------------------------ learn from the sample
    def _update_learn_buttons(self):
        idle = self.step_i is None and not self.training
        self.save_train_btn.setEnabled(idle and self.acq_done and not self.saved_to_train and self.clf is not None)
        self.class_combo.setEnabled(idle)
        self.retrain_btn.setEnabled(self.training or (idle and self.clf is not None))
        self.retrain_btn.setText("Cancel training" if self.training else "Retrain model")
        self.split_combo.setEnabled(not self.training)
        self.use_model_btn.setEnabled(idle and self.new_model is not None)

    def save_to_training(self):
        """Copy the finished acquisition into <TRAIN_DATA_DIR>/<class>/<time>/ with the training naming."""
        if self.training or self.step_i is not None or not self.acq_done or self.saved_to_train:
            return
        if self.gate_problem:
            self.learn_text.setText(self.gate_problem)
            return
        label = self.class_combo.currentData()
        if not label:                                             # no default: the label must be chosen on purpose
            self.learn_text.setText("Choose the true class of this sample first.")
            return
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        safe = re.sub(r"[^A-Za-z0-9]+", "-", label).strip("-") or "sample"
        folder = TRAIN_DATA_DIR / label / stamp                   # folder name = class label, as the script expects
        try:
            paths = self._write_steps(folder, lambda vg: f"{stamp}_ch2_{safe}_inject_{f'{vg:.1f}'.replace('.', '_')}V.csv")
        except OSError as err:
            self.learn_text.setText(f"Could not write to the training folder ({err}).")
            return
        self.saved_to_train = True
        self._update_learn_buttons()
        n = len(list((TRAIN_DATA_DIR / label).rglob("*.csv")))
        self.learn_text.setText(f"Saved {len(paths)} recordings as “{label}” to {folder}  –  the class now has {n} files. "
                                "Press “Retrain model” when you have added everything.")

    def start_retrain(self):
        if self.training:                                         # same button cancels
            self._kill_training()
            return
        if self.step_i is not None:
            self.learn_text.setText("Wait for the acquisition to finish.")
            return
        for what, path, ok in (("training script", TRAIN_SCRIPT, TRAIN_SCRIPT.is_file()),
                               ("training dataset folder", TRAIN_DATA_DIR, TRAIN_DATA_DIR.is_dir())):
            if not ok:
                self.learn_text.setText(f"Cannot find the {what}: {path}  (set TRAIN_SCRIPT / TRAIN_DATA_DIR at the top of the tab file).")
                return
        self.run_name = time.strftime("snn_%Y%m%d_%H%M%S")
        args = ["-u", str(TRAIN_SCRIPT), "--data", str(TRAIN_DATA_DIR), "--out", str(TRAIN_OUT_DIR),
                "--run-name", self.run_name, "--epochs", str(TRAIN_EPOCHS), "--split", self.split_combo.currentData()]
        self.proc = QProcess(self)                                # separate process: the GUI and the BLE link stay alive
        self.proc.setProcessChannelMode(QProcess.MergedChannels)
        self.proc.setWorkingDirectory(str(TRAIN_SCRIPT.parent))
        self.proc.readyReadStandardOutput.connect(self._train_output)
        self.proc.finished.connect(self._train_finished)
        self.proc.errorOccurred.connect(self._train_error)
        self.train_log.clear(); self.train_bar.show(); self.train_log.show()
        self.train_bar.setRange(0, 0)                             # busy until the first epoch line
        self.new_model, self.training = None, True
        self._update_learn_buttons()
        self.learn_text.setText("Training… (reading the dataset, then 160 epochs; this can take a few minutes)")
        self.proc.start(sys.executable, args)

    def _train_output(self):
        text = bytes(self.proc.readAllStandardOutput()).decode(errors="replace")
        for line in text.splitlines():
            if line.strip():
                self.train_log.appendPlainText(line)
            m = re.match(r"\s*epoch\s+(\d+)", line)
            if m:
                self.train_bar.setRange(0, TRAIN_EPOCHS); self.train_bar.setValue(int(m.group(1)))

    def _train_error(self, err):
        if err == QProcess.FailedToStart:
            self.training = False
            self.train_bar.setRange(0, TRAIN_EPOCHS); self.train_bar.setValue(0)
            self.learn_text.setText(f"Could not start Python ({sys.executable}).")
            self._update_learn_buttons()

    def _kill_training(self):
        if self.proc is not None and self.proc.state() != QProcess.NotRunning:
            self.proc.kill()
            self.proc.waitForFinished(3000)

    def _train_finished(self, code, status):
        self.training = False
        self.train_bar.setRange(0, TRAIN_EPOCHS)
        model = TRAIN_OUT_DIR / self.run_name / "model.pt"
        if code != 0 or status != QProcess.NormalExit or not model.is_file():
            self.train_bar.setValue(0)
            self.learn_text.setText("Training did not finish (cancelled or failed) – see the log above. "
                                    "The model in use is unchanged.")
            self._update_learn_buttons()
            return
        self.train_bar.setValue(TRAIN_EPOCHS)
        self.new_model = model
        try:
            r = json.loads((model.parent / "config.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            r = {}
        msg = f"Training finished ({self.run_name}): {r.get('n_train', '?')} training segments"
        if "validation_accuracy" in r:
            msg += (f"; validation {r['split']}: accuracy {r['validation_accuracy']:.0%}, balanced accuracy "
                    f"{r['validation_balanced_accuracy']:.0%} on {r['n_validation']} segments")
        if set(r.get("labels", self.clf.labels)) != set(self.clf.labels):
            msg += f". NOTE: the classes changed: {r['labels']}"
        msg += self._compare_on_sample(model)
        self.learn_text.setText(msg + ".  Press “Use new model” to switch (the old model is kept as a backup).")
        self._update_learn_buttons()

    def _compare_on_sample(self, model_path: Path) -> str:
        """Old vs new model on the sample on screen (if the sample was saved, the new model has trained on it)."""
        if not self.acq_done:
            return ""
        traces = [(vg, np.array(r["t"]), np.array(r["vd_mV"]) / 1000.0) for (vg, _), r in zip(self.steps, self.rec)]
        try:
            old, new = self.clf.classify(traces), SNNClassifier(model_path).classify(traces)
        except Exception:                                         # noqa: BLE001 - purely informative
            return ""
        note = " – it was in the training data" if self.saved_to_train else ""
        return (f". This sample: old model → {old.best} {old.probabilities[old.best]:.0%}, "
                f"new model → {new.best} {new.probabilities[new.best]:.0%}{note}")

    def use_new_model(self):
        if self.training or self.step_i is not None or self.new_model is None:
            return
        backup = None
        try:
            if MODEL_PATH.is_file():
                backup = MODEL_PATH.with_name(time.strftime("model_backup_%Y%m%d_%H%M%S.pt"))
                shutil.copy2(MODEL_PATH, backup)
            shutil.copy2(self.new_model, MODEL_PATH)
        except OSError as err:
            self.learn_text.setText(f"Could not replace the model ({err}).")
            return
        used, self.new_model = self.new_model.parent.name, None
        self.load_model()                                         # rebuilds the cards (the classes may have changed)
        self.clear_result()
        self._update_learn_buttons()
        self.train_bar.hide(); self.train_log.hide()
        self.learn_text.setText(f"Now using {used}." + (f" The previous model is saved as {backup.name}." if backup else ""))

    # ------------------------------------------------------------------------------ classification
    def clear_result(self):
        self.progress.setValue(0)
        self.result.setText("")
        self.highlight(None)
        for c in self.active:
            self.bars[c].setValue(0); self.bars[c].setFormat("–")

    def start_classification(self):
        if self.clf is None:
            self.progress_text.setText("No model loaded.")
            return
        if self.step_i is not None:
            self.progress_text.setText("Acquisition still running – wait for “Data acquisition complete”.")
            return
        if not self.acq_done:
            self.progress_text.setText("No complete acquisition yet – press “Auto acquire” first.")
            return
        if self.gate_problem:
            self.progress_text.setText(self.gate_problem)
            return
        traces = [(vg, np.array(r["t"]), np.array(r["vd_mV"]) / 1000.0)      # the model works in volts
                  for (vg, _), r in zip(self.steps, self.rec)]
        try:
            pred = self.clf.classify(traces)
        except NoUsableData as err:
            self.progress_text.setText(f"No usable data ({err}) – acquire again.")
            return
        self._mark_cycles(pred)
        self.clear_result()
        self.spin(pred.best, lambda: self.reveal(pred))

    def _mark_cycles(self, pred):
        """Red dots at the start of every spike cycle the model saw (on the frozen trace)."""
        xs, ys = [], []
        for st, r in zip(pred.steps, self.rec):
            if not st.cycles:
                continue
            t, v = np.array(r["t"]), np.array(r["vd_mV"]) / 1000.0
            for c in st.cycles:
                tc = st.t_first + c["start_s"]
                xs.append(tc - self.t_origin); ys.append(float(np.interp(tc, t, v)))
        self.c_cycles.setData(xs, ys)

    def spin(self, best, done):
        """Frame runs over the cards, fast then slowing, and stops on `best`; fills the progress bar."""
        best = _key(best)
        n = len(self.active)
        path = [self.active[i % n] for i in range(2 * n + self.active.index(best) + 1)]
        delays = [int(60 + 340 * (k / (len(path) - 1)) ** 2.5) for k in range(len(path))]
        self.start_btn.setEnabled(False); self.acq_btn.setEnabled(False)
        self.progress_text.setText("Classifying…")
        state = {"k": 0}

        def step():
            k = state["k"]
            self.highlight(path[k])
            self.progress.setValue(int(100 * (k + 1) / len(path)))
            state["k"] += 1
            if state["k"] < len(path):
                QTimer.singleShot(delays[k], step)
            else:
                QTimer.singleShot(250, done)
        step()

    def reveal(self, pred):
        best = _key(pred.best)
        self.highlight(best, final=True)
        for c in self.active:
            p = pred.probabilities.get(self.label_of[c], 0.0)
            self.bars[c].setValue(int(round(p * 1000))); self.bars[c].setFormat(f"{p:.0%}")
        self.result.setText(f"{_info(pred.best)[2]}&nbsp;&nbsp;&nbsp;{pred.probabilities[pred.best]:.0%}")
        self.progress.setValue(100)
        sp = "&nbsp;&nbsp;·&nbsp;&nbsp;"
        per = sp.join(f"{VGS_HTML} = {s.bias_V:.1f} V: {s.n_cycles} cycles → {s.n_segments} seg." if s.n_segments
                      else f"{VGS_HTML} = {s.bias_V:.1f} V: unused ({s.note})" for s in pred.steps)
        self.progress_text.setText(f"Done – mean over {pred.n_segments} segments.&nbsp;&nbsp;&nbsp;{per}")
        self.start_btn.setEnabled(True); self.acq_btn.setEnabled(True)

    # ------------------------------------------------------------------------------ periodic update
    def refresh(self):
        if self.isVisible():                                      # hidden tab: nothing to draw yet
            self._draw()

    def _draw(self):
        if len(self.disp_t) < 2 or self.view == "frozen":
            return
        t, v = np.fromiter(self.disp_t, float), np.fromiter(self.disp_v, float)
        if self.view == "live":
            keep = t >= t[-1] - DISPLAY_S
            t, v = t[keep], v[keep]
            self.p_trace.setXRange(t[-1] - DISPLAY_S, t[-1], padding=0)
        self.c_trace.setData(t, v)
        if self.y_range is None or len(t) % 20 == 0:
            self._update_y(v)
        msg = f"{VGS_HTML} (CH3): {float(np.median(self.vg_hist)):.3f} V"
        if self.step_i is not None and self.step_i < len(self.steps):
            msg += (f"&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;Acquiring step {self.step_i + 1}/{len(self.steps)} at "
                    f"{VGS_HTML} = {self.steps[self.step_i][0]:.1f} V: {self._seconds(self.step_i):.1f}/{self.duration:g} s")
            self.progress.setValue(int(100 * min(1.0, self.disp_t[-1] / (self.duration * len(self.steps)))))
        self.status.setText(msg)

    def _update_y(self, v):
        """Move the voltage axis only when data leave it or fill much less of it (no jitter)."""
        lo, hi = float(np.nanmin(v)), float(np.nanmax(v))
        pad = max(0.05 * (hi - lo), 0.02)
        want = (lo - pad, hi + pad)
        cur = self.y_range
        if cur is None or want[0] < cur[0] or want[1] > cur[1] or (want[1] - want[0]) < 0.6 * (cur[1] - cur[0]):
            self.y_range = want
            self.p_trace.setYRange(*want, padding=0)

    def _place_banner(self):
        if self.y_range:
            x_lo, x_hi = self.p_trace.viewRange()[0]
            self.banner.setPos((x_lo + x_hi) / 2, (self.y_range[0] + self.y_range[1]) / 2)

    # ------------------------------------------------------------------------------ full-screen (presentation) mode
    def toggle_present(self):
        h = self.host
        if not self.presenting:
            self._hidden = [w for w in h.children() if isinstance(w, QWidget) and w is not h.tabs and w.isVisible()]
            for w in self._hidden:
                w.hide()
            self._tabs_geom = h.tabs.geometry()
            h.tabs.tabBar().hide()
            h.tabs.setCurrentWidget(self)
            self.presenting = True
            self.learn_panel.hide()
            self.present_btn.setText("Exit full screen")
            h.showFullScreen()
            scr = QApplication.primaryScreen().size()
            w = int(min(0.2 * scr.width(), 0.24 * scr.height()))
            self.set_tile_size(w, int(w * TILE_H / TILE_W))
        else:
            for w in self._hidden:
                w.show()
            h.tabs.tabBar().show()
            h.tabs.setGeometry(self._tabs_geom)
            self.presenting = False
            self.learn_panel.show()
            self.present_btn.setText("Full screen")
            self.set_tile_size(TILE_W, TILE_H)
            h.showNormal(); h.showMaximized()
        self._fit()

    def _fit(self):
        if self.presenting:
            self.host.tabs.setGeometry(self.host.rect().adjusted(10, 6, -10, -6))

    def eventFilter(self, obj, event):
        if obj is self.host and event.type() == QEvent.Resize:
            self._fit()
        return False