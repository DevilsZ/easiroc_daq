"""Qt (PySide6) の GUI。1024x600 の画面に収まるように作ってある。

スレッドの決まりごと (旧 tkinter 版が不安定だった原因への対策):
  - Qt のウィジェットは GUI スレッドからしか触らない
  - 時間のかかる操作 (接続・HV・モニタ) はワーカースレッド 1 本で順番に実行し、
    終わったかどうかはタイマーで確認する (ワーカーから GUI を直接触らない)
  - ログはキューに入れ、タイマーで GUI に表示する
"""

from __future__ import annotations

import logging
import logging.handlers
import queue
import sys
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from typing import Callable

from PySide6.QtCore import QTimer
from PySide6.QtGui import QCloseEvent, QFont
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDoubleSpinBox, QFormLayout, QGridLayout, QGroupBox, QHBoxLayout,
    QLabel, QLineEdit, QMainWindow, QMessageBox, QPlainTextEdit, QPushButton, QSpinBox,
    QTabWidget, QVBoxLayout, QWidget,
)

from .config import LEADER, DaqConfig
from .module import HV_MAX
from .run import RunState
from .session import DaqSession

log = logging.getLogger(__name__)

POLL_MS = 250
RATE_WINDOW_S = 10.0


def new_run_name() -> str:
    return datetime.now().strftime("run_%Y%m%d_%H%M%S")


class ModulePanel(QGroupBox):
    """1 モジュール分: 接続・HV・モニタ表示。"""

    def __init__(self, name: str, host: str, default_hv: float, window: MainWindow):
        super().__init__(f"{name}  ({host})")
        self.name = name
        self.window = window

        self.connect_button = QPushButton("接続・設定送信")
        self.state_label = QLabel("未接続")
        self.hv_spin = QDoubleSpinBox()
        self.hv_spin.setRange(0.0, HV_MAX)
        self.hv_spin.setDecimals(1)
        self.hv_spin.setSingleStep(0.5)
        self.hv_spin.setValue(default_hv)
        self.hv_spin.setSuffix(" V")
        self.ramp_button = QPushButton("HV 設定")
        self.off_button = QPushButton("HV OFF")
        self.off_button.setStyleSheet("QPushButton { color: #b00020; font-weight: bold; }"
                                      "QPushButton:disabled { color: #9e9e9e; }")
        self.read_button = QPushButton("読む")
        self.monitor_label = QLabel("HV ---  I ---  T ---")

        grid = QGridLayout(self)
        grid.addWidget(self.connect_button, 0, 0)
        grid.addWidget(self.state_label, 0, 1, 1, 3)
        grid.addWidget(self.hv_spin, 1, 0)
        grid.addWidget(self.ramp_button, 1, 1)
        grid.addWidget(self.off_button, 1, 2)
        grid.addWidget(self.read_button, 1, 3)
        grid.addWidget(self.monitor_label, 2, 0, 1, 4)

        self.connect_button.clicked.connect(self._connect)
        self.ramp_button.clicked.connect(self._ramp)
        self.off_button.clicked.connect(self._hv_off)
        self.read_button.clicked.connect(self._read_monitor)

    @property
    def connected(self) -> bool:
        return self.name in self.window.session.modules

    def _connect(self) -> None:
        self.state_label.setText("接続中…")
        self.window.submit(f"{self.name}: 接続", lambda: self.window.session.connect(self.name),
                           lambda version: self.state_label.setText(f"接続済み  {version}"),
                           on_error=lambda e: self.state_label.setText("接続失敗"), owner=self.name)

    def _ramp(self) -> None:
        target = self.hv_spin.value()
        self.window.submit(f"{self.name}: HV → {target:.1f} V",
                           lambda: self.window.session.ramp_hv(self.name, target),
                           lambda v: self._read_monitor(), owner=self.name)

    def _hv_off(self) -> None:
        # 緊急用なのでワーカーの順番待ちをせず、別スレッドですぐ実行する
        self.window.session.hv_abort.set()
        self.window.submit(f"{self.name}: HV OFF", lambda: self.window.session.hv_off(self.name),
                           lambda _: self._read_monitor(), urgent=True, owner=self.name)

    def _read_monitor(self) -> None:
        self.window.submit(f"{self.name}: モニタ読み出し",
                           lambda: self.window.session.read_monitor(self.name), self._show_monitor,
                           owner=self.name)

    def _show_monitor(self, m) -> None:
        self.monitor_label.setText(f"HV {m.hv_v:6.2f} V   I {m.current_ua:5.2f} uA   "
                                   f"T {m.temperature1_c:4.1f} / {m.temperature2_c:4.1f} °C")

    def update_enabled(self, busy: bool, running: bool) -> None:
        """busy: このモジュールの操作が実行中・順番待ち。"""
        self.connect_button.setEnabled(not busy and not running)
        for w in (self.ramp_button, self.read_button, self.hv_spin):
            w.setEnabled(self.connected and not busy and not running)
        self.off_button.setEnabled(self.connected)


class RunPanel(QWidget):
    """ラン設定・開始/停止・進行状況。"""

    def __init__(self, window: MainWindow):
        super().__init__()
        self.window = window
        defaults = window.config.run

        self.name_edit = QLineEdit(new_run_name())
        self.events_spin = QSpinBox()
        self.events_spin.setRange(1, 10_000_000)
        self.events_spin.setValue(defaults.events_per_file)
        self.files_spin = QSpinBox()
        self.files_spin.setRange(0, 1_000_000)
        self.files_spin.setSpecialValueText("停止まで")
        self.files_spin.setValue(defaults.n_files)
        self.start_button = QPushButton("START")
        self.stop_button = QPushButton("STOP")
        for button, color in ((self.start_button, "#1b5e20"), (self.stop_button, "#b00020")):
            button.setMinimumHeight(44)
            button.setStyleSheet(f"QPushButton {{ font-size: 16px; font-weight: bold; color: {color}; }}"
                                 "QPushButton:disabled { color: #9e9e9e; }")

        form = QFormLayout()
        form.addRow("ラン名", self.name_edit)
        form.addRow("イベント数 / ファイル", self.events_spin)
        form.addRow("ファイル数", self.files_spin)
        buttons = QVBoxLayout()
        buttons.addWidget(self.start_button)
        buttons.addWidget(self.stop_button)

        self.labels: dict[str, QLabel] = {}
        status = QGridLayout()
        for row, (key, title) in enumerate([
            ("state", "状態"), ("file", "ファイル"), ("parent", "親機イベント"),
            ("child", "子機イベント"), ("diff", "子機 − 親機"), ("rate", "レート"), ("elapsed", "経過時間"),
        ]):
            status.addWidget(QLabel(title), row, 0)
            self.labels[key] = QLabel("-")
            status.addWidget(self.labels[key], row, 1)

        layout = QHBoxLayout(self)
        layout.addLayout(form, 3)
        layout.addLayout(buttons, 1)
        layout.addLayout(status, 3)

        self.start_button.clicked.connect(self._start)
        self.stop_button.clicked.connect(window.session.stop_run)
        self._rate_samples: list[tuple[float, int]] = []

    def _start(self) -> None:
        settings = replace(self.window.config.run, events_per_file=self.events_spin.value(),
                           n_files=self.files_spin.value())
        try:
            self.window.session.start_run(self.name_edit.text().strip(), settings)
        except Exception as error:  # noqa: BLE001
            QMessageBox.warning(self, "ランを開始できません", str(error))
            return
        self._rate_samples.clear()

    def refresh(self) -> None:
        run = self.window.session.run
        if run is None:
            return
        s = run.status()
        current = {n: r.events for n, r in s.readers.items()}
        total = {n: s.total_events.get(n, 0) + current.get(n, 0) for n in s.total_events}
        n_files = "停止まで" if not run.settings.n_files else str(run.settings.n_files)
        self.labels["state"].setText(f"{s.state.value}  {s.message}")
        self.labels["file"].setText(f"{s.file_index}  (完了 {s.files_done} / {n_files})")
        self.labels["parent"].setText(f"{current.get(LEADER, 0)}  (計 {total.get(LEADER, 0)})")
        followers = [n for n in current if n != LEADER]
        if followers:
            child = followers[0]
            self.labels["child"].setText(f"{current[child]}  (計 {total.get(child, 0)})")
            self.labels["diff"].setText(str(current[child] - current.get(LEADER, 0)))
        self.labels["elapsed"].setText(_format_duration(time.time() - s.started_at))
        self.labels["rate"].setText(self._rate(total.get(LEADER, 0)))
        if s.state in (RunState.FINISHED, RunState.FAILED) and self.name_edit.text() == s.name:
            self.name_edit.setText(new_run_name())

    def _rate(self, events: int) -> str:
        now = time.monotonic()
        self._rate_samples.append((now, events))
        while self._rate_samples and now - self._rate_samples[0][0] > RATE_WINDOW_S:
            self._rate_samples.pop(0)
        (t0, e0), (t1, e1) = self._rate_samples[0], self._rate_samples[-1]
        return f"{(e1 - e0) / (t1 - t0):.2f} Hz" if t1 > t0 else "-"

    def update_enabled(self, busy: bool, running: bool) -> None:
        ready = LEADER in self.window.session.modules
        self.start_button.setEnabled(ready and not busy and not running)
        self.stop_button.setEnabled(running)
        for w in (self.name_edit, self.events_spin, self.files_spin):
            w.setEnabled(not running)


class ExpertPanel(QWidget):
    """めったに使わない操作 (テスト電荷・トリガー設定など)。"""

    def __init__(self, window: MainWindow):
        super().__init__()
        self.window = window
        self.module_combo = QComboBox()
        self.module_combo.addItems(window.config.module_names()[::-1])
        self.buttons: list[QPushButton] = []

        grid = QGridLayout(self)
        grid.addWidget(QLabel("対象モジュール"), 0, 0)
        grid.addWidget(self.module_combo, 0, 1)
        self._add_button(grid, 0, 2, "YAML を読み直して送信",
                         lambda m: self.window.session.reconfigure(m))

        self._add_spin_row(grid, 1, "テスト電荷を入れる ch (-1: OFF)", -1, 63, -1,
                           lambda m, v: self._module(m).inject_test_charge_to(v))
        self.charge_combo = QComboBox()
        self.charge_combo.addItems(["0: CAL2", "1: CAL1", "2: CAL2+CAL1"])
        grid.addWidget(QLabel("テスト電荷の入力"), 2, 0)
        grid.addWidget(self.charge_combo, 2, 1)
        self._add_button(grid, 2, 2, "設定",
                         lambda m: self._module(m).send_test_charge(self.charge_combo.currentIndex()))
        self._add_spin_row(grid, 3, "TESTPIN", 0, 255, 0, lambda m, v: self._module(m).send_test_pin(v))
        self._add_spin_row(grid, 4, "STP モード", 0, 8, window.config.stp_mode,
                           lambda m, v: self._module(m).send_stp_mode(v))
        self._add_spin_row(grid, 5, "トリガーモード", 0, 7, 0,
                           lambda m, v: self._module(m).send_trigger_mode(v))
        grid.setRowStretch(6, 1)

    def _module(self, name: str):
        return self.window.session.modules[name]

    def _add_button(self, grid, row, col, text, action: Callable[[str], object]) -> None:
        button = QPushButton(text)
        button.clicked.connect(lambda: self._run(text, action))
        grid.addWidget(button, row, col)
        self.buttons.append(button)

    def _add_spin_row(self, grid, row, text, low, high, value, action) -> None:
        spin = QSpinBox()
        spin.setRange(low, high)
        spin.setValue(value)
        grid.addWidget(QLabel(text), row, 0)
        grid.addWidget(spin, row, 1)
        self._add_button(grid, row, 2, "設定", lambda m: action(m, spin.value()))

    def _run(self, text: str, action: Callable[[str], object]) -> None:
        name = self.module_combo.currentText()
        if name not in self.window.session.modules:
            QMessageBox.warning(self, "未接続", f"{name} は接続されていません")
            return
        self.window.submit(f"{name}: {text}", lambda: action(name))

    def update_enabled(self, busy: bool, running: bool) -> None:
        for button in self.buttons:
            button.setEnabled(not busy and not running)


class MainWindow(QMainWindow):
    def __init__(self, config: DaqConfig, log_queue: queue.Queue):
        super().__init__()
        self.config = config
        self.session = DaqSession(config)
        self.log_queue = log_queue
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="worker")
        self._urgent = ThreadPoolExecutor(max_workers=1, thread_name_prefix="urgent")
        self._pending: list[tuple[str, Future, Callable, Callable | None, str | None]] = []
        self._shutdown: Future | None = None

        self.setWindowTitle("VME-EASIROC DAQ")
        self.resize(1024, 600)

        self.module_panels = [
            ModulePanel(name, config.modules[name].host, config.modules[name].hv_v, self)
            for name in config.module_names()[::-1]  # 親機を左に
        ]
        self.run_panel = RunPanel(self)
        self.expert_panel = ExpertPanel(self)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(2000)
        self.log_view.setFont(QFont("Monospace", 9))
        self.busy_label = QLabel("")

        modules_row = QHBoxLayout()
        for panel in self.module_panels:
            modules_row.addWidget(panel)
        tabs = QTabWidget()
        tabs.addTab(self.run_panel, "ラン")
        tabs.addTab(self.expert_panel, "詳細設定")

        central = QWidget()
        layout = QVBoxLayout(central)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.addLayout(modules_row)
        layout.addWidget(tabs)
        layout.addWidget(self.log_view, 1)
        self.setCentralWidget(central)
        self.statusBar().addWidget(self.busy_label)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._poll)
        self._timer.start(POLL_MS)
        self._poll()

    # ---- ワーカー ------------------------------------------------------------------

    def submit(self, title: str, task: Callable[[], object], on_done: Callable = lambda _: None,
               on_error: Callable | None = None, urgent: bool = False, owner: str | None = None) -> None:
        """task をワーカースレッドで実行し、終わったら GUI スレッドで on_done(結果) を呼ぶ。

        owner: どのモジュールの操作か (そのモジュールのボタンだけを実行中は押せなくする)。
        """
        log.info("%s", title)
        executor = self._urgent if urgent else self._worker
        self._pending.append((title, executor.submit(task), on_done, on_error, owner))
        self._update_enabled()

    def _poll(self) -> None:
        for item in [p for p in self._pending if p[1].done()]:
            self._pending.remove(item)
            title, future, on_done, on_error, _ = item
            error = future.exception()
            if error is None:
                on_done(future.result())
            else:
                log.error("%s: failed: %s", title, error)
                if on_error is not None:
                    on_error(error)
                QMessageBox.warning(self, "エラー", f"{title}\n\n{error}")
        self._drain_log()
        self.run_panel.refresh()
        self._update_enabled()
        if self._shutdown is not None and self._shutdown.done():
            self._shutdown = None
            self._timer.stop()
            self.close()

    def _update_enabled(self) -> None:
        busy = bool(self._pending)
        running = self.session.run is not None and self.session.run.is_active()
        for panel in self.module_panels:
            panel.update_enabled(any(p[4] == panel.name for p in self._pending), running)
        self.run_panel.update_enabled(busy, running)
        self.expert_panel.update_enabled(busy, running)
        self.busy_label.setText("実行中: " + ", ".join(p[0] for p in self._pending) if busy else "")

    def _drain_log(self) -> None:
        while True:
            try:
                record = self.log_queue.get_nowait()
            except queue.Empty:
                return
            line = f"{datetime.fromtimestamp(record.created):%H:%M:%S} {record.levelname[0]} {record.getMessage()}"
            self.log_view.appendPlainText(line)

    # ---- 終了 --------------------------------------------------------------------

    def closeEvent(self, event: QCloseEvent) -> None:
        if getattr(self, "_closed", False):
            self._worker.shutdown(wait=False, cancel_futures=True)
            self._urgent.shutdown(wait=False)
            event.accept()
            return
        event.ignore()
        if self._shutdown is not None:
            return
        running = self.session.run is not None and self.session.run.is_active()
        message = "ランを止めて終了しますか?\n\n" if running else ""
        message += "HV を 0 V に下げますか?"
        answer = QMessageBox.question(
            self, "終了", message,
            QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel, QMessageBox.Yes)
        if answer == QMessageBox.Cancel:
            return
        hv_off = answer == QMessageBox.Yes
        self.busy_label.setText("終了処理中…")
        self._shutdown = self._urgent.submit(self._close_session, hv_off)

    def _close_session(self, hv_off: bool) -> None:
        self.session.close(hv_off=hv_off)
        self._closed = True


def run_gui(config: DaqConfig) -> int:
    log_queue: queue.Queue = queue.Queue()
    handler = logging.handlers.QueueHandler(log_queue)
    handler.setLevel(logging.INFO)
    logging.getLogger().addHandler(handler)

    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(config, log_queue)
    if app.primaryScreen() and app.primaryScreen().availableGeometry().width() <= 1024:
        window.showMaximized()
    else:
        window.show()
    return app.exec()


def _format_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    return f"{seconds // 3600:d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"
