"""コマンドライン (画面なしでラズパイを ssh 越しに使うとき用)。

例:
  python -m easiroc gui                         # GUI
  python -m easiroc status                      # ファームウェア版・HV・温度を表示 (設定は送らない)
  python -m easiroc configure                   # YAML の設定を全モジュールに送る
  python -m easiroc hv parent 41.0              # HV をランプで変更
  python -m easiroc hv-off                      # 全モジュールの HV を 0 V へ
  python -m easiroc run --name zozan01 --events 1000 --files 0 --hv
  python -m easiroc match --run data/zozan01    # 親機・子機の対応付け
  python -m easiroc emulator --rate 5           # ハードウェアなしで試す
"""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import signal
import sys
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path

DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / "daq_config.yml"


def setup_logging(log_dir: Path, verbose: bool = False) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    file_handler = logging.handlers.RotatingFileHandler(
        log_dir / "easiroc.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    file_handler.setFormatter(fmt)
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    root = logging.getLogger()
    root.handlers[:] = [file_handler, console]
    root.setLevel(logging.DEBUG if verbose else logging.INFO)


def default_run_name() -> str:
    return datetime.now().strftime("run_%Y%m%d_%H%M%S")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m easiroc", description="VME-EASIROC DAQ")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="daq_config.yml")
    parser.add_argument("-v", "--verbose", action="store_true", help="通信の詳細もログに出す")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("gui", help="GUI を起動")
    sub.add_parser("status", help="ファームウェア版と HV・電流・温度を表示")
    sub.add_parser("configure", help="YAML の設定を全モジュールに送る")

    p = sub.add_parser("hv", help="HV をランプで変更")
    p.add_argument("module")
    p.add_argument("volts", type=float)

    p = sub.add_parser("hv-off", help="HV を 0 V にする")
    p.add_argument("module", nargs="?", help="省略時は全モジュール")

    p = sub.add_parser("run", help="データ取得")
    p.add_argument("--name", default=None, help="ラン名 (省略時は日時)")
    p.add_argument("--events", type=int, default=None, help="1 ファイルあたりの親機イベント数")
    p.add_argument("--files", type=int, default=None, help="ファイル数 (0 = Ctrl+C まで)")
    p.add_argument("--hv", action="store_true", help="開始前に daq_config.yml の hv_v までランプする")
    p.add_argument("--keep-hv", action="store_true", help="終了後も HV を下げない")

    p = sub.add_parser("match", help="親機・子機イベントの対応付け")
    p.add_argument("files", nargs="*", type=Path, help="parent.ts.csv child.ts.csv")
    p.add_argument("--run", type=Path, help="ラン全体 (例: data/zozan01)。各ファイルの対応表を書く")
    p.add_argument("--tolerance-ms", type=float, default=None)

    p = sub.add_parser("emulator", help="モジュール 2 台のエミュレータを起動")
    p.add_argument("--rate", type=float, default=5.0, help="トリガーレート [Hz]")
    p.add_argument("--drop", type=float, default=0.0, help="子機がイベントを落とす確率")
    p.add_argument("--extra", type=float, default=0.0, help="子機の nev が余分に進む確率")

    args = parser.parse_args(argv)

    if args.command == "match":
        return _match(args)
    if args.command == "emulator":
        from .emulator import EmulatorFaults, run_forever
        logging.basicConfig(level=logging.INFO)
        run_forever(args.rate, EmulatorFaults(args.drop, args.extra))
        return 0

    from .config import load_config
    config = load_config(args.config)
    setup_logging(config.path.parent / "logs", args.verbose)

    if args.command == "gui":
        from .gui import run_gui
        return run_gui(config)
    return _hardware_command(args, config)


def _hardware_command(args, config) -> int:
    from .session import DaqSession

    session = DaqSession(config)
    log = logging.getLogger("easiroc.cli")
    try:
        if args.command == "status":
            for name in config.module_names():
                version = session.connect(name, configure=False)
                m = session.read_monitor(name)
                print(f"{name:7s} {config.modules[name].host:15s} {version}  HV {m.hv_v:6.2f} V  "
                      f"I {m.current_ua:6.2f} uA  T {m.temperature1_c:5.1f}/{m.temperature2_c:5.1f} C")
            session.close(hv_off=False)
            return 0

        if args.command == "configure":
            for name in config.module_names():
                session.connect(name)
            session.close(hv_off=False)
            return 0

        if args.command in ("hv", "hv-off"):
            names = [args.module] if getattr(args, "module", None) else config.module_names()
            for name in names:
                session.connect(name, configure=False)
                if args.command == "hv":
                    v = session.ramp_hv(name, args.volts)
                    print(f"{name}: HV {v:.2f} V")
                else:
                    session.hv_off(name)
            session.close(hv_off=False)
            return 0

        if args.command == "run":
            return _run(args, config, session, log)
    except KeyboardInterrupt:
        log.warning("interrupted")
        session.close()
        return 1
    except Exception:
        log.exception("command failed")
        session.close()
        return 1
    return 0


def _run(args, config, session, log) -> int:
    for name in config.module_names():
        session.connect(name)
    if args.hv:
        for name in config.module_names():
            session.ramp_hv(name, config.modules[name].hv_v)

    settings = replace(
        config.run,
        events_per_file=args.events or config.run.events_per_file,
        n_files=config.run.n_files if args.files is None else args.files,
    )
    run = session.start_run(args.name or default_run_name(), settings)

    # Ctrl+C (と kill) で「今のファイルを閉じてから止める」
    def request_stop(signum, frame):
        log.warning("stop requested (signal %d); finishing the current file", signum)
        run.stop()
    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)

    while run.is_active():
        time.sleep(5.0)
        s = run.status()
        counts = "  ".join(f"{n}={s.total_events.get(n, 0) + r.events}" for n, r in s.readers.items())
        log.info("file %d  %s", s.file_index, counts)
    status = run.status()
    session.close(hv_off=None if not args.keep_hv else False)
    log.info("run finished: %s", status.message)
    return 0 if status.state.value == "finished" else 1


def _match(args) -> int:
    from .sync import match_events, read_ts_csv, write_pairs

    if args.run is not None:
        directory, name = args.run.parent, args.run.name
        pairs = []
        i = 0
        while (p := directory / f"{name}_parent_{i}.ts.csv").exists():
            pairs.append((i, p, directory / f"{name}_child_{i}.ts.csv"))
            i += 1
    elif len(args.files) == 2:
        pairs = [(None, args.files[0], args.files[1])]
    else:
        print("give two .ts.csv files or --run", file=sys.stderr)
        return 2

    for index, parent_path, child_path in pairs:
        if not child_path.exists():
            print(f"skip {parent_path.name}: {child_path.name} not found")
            continue
        result = match_events(read_ts_csv(parent_path), read_ts_csv(child_path), args.tolerance_ms)
        out = parent_path.with_name(parent_path.name.replace("_parent_", "_match_").replace(".ts.csv", ".csv"))
        write_pairs(result, out)
        label = parent_path.name if index is None else f"file {index}"
        print(f"{label}: {result.summary()}")
        for event, k_before, k_after in result.slips:
            print(f"    nev slip at parent event {event}: k {k_before} -> {k_after}")
    return 0
