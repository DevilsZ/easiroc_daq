"""エミュレータ 2 台を相手にランを回し、ファイルと対応付けを確認する (実機なしの総合テスト)。"""

import struct
from dataclasses import replace

from conftest import ROOT
from easiroc.config import load_config
from easiroc.emulator import EmulatorFaults, EmulatorPair
from easiroc.readout import event_length
from easiroc.run import RunState
from easiroc.session import DaqSession
from easiroc.sync import match_events, read_ts_csv


def make_config(tmp_path, ports):
    config = load_config(ROOT / "daq_config.emulator.yml")
    for name, (udp, tcp) in ports.items():
        config.modules[name].udp_port = udp
        config.modules[name].tcp_port = tcp
    config.run = replace(config.run, output_dir=tmp_path, child_drain_s=0.3)
    config.ramp = replace(config.ramp, wait_s=0.0)
    return config


def count_events(path):
    data = path.read_bytes()
    n, pos = 0, 0
    while pos < len(data):
        (header,) = struct.unpack_from(">I", data, pos)
        pos += 4 + 4 * event_length(header)
        n += 1
    assert pos == len(data)
    return n


def test_two_module_run(tmp_path, free_ports):
    p_udp, p_tcp, c_udp, c_tcp = free_ports(4)
    ports = {"parent": (p_udp, p_tcp), "child": (c_udp, c_tcp)}
    emu = EmulatorPair(rate_hz=100.0, faults=EmulatorFaults(drop_event=0.01, extra_count=0.005),
                       seed=7, ports=ports)
    session = DaqSession(make_config(tmp_path, ports))
    try:
        for name in ("child", "parent"):
            session.connect(name)
        assert session.ramp_hv("parent", 41.0) > 40.5
        settings = replace(session.config.run, events_per_file=400, n_files=2)
        run = session.start_run("emutest", settings)
        run.wait(60)
        assert run.status().state == RunState.FINISHED
    finally:
        session.close(hv_off=True)
        emu.close()

    assert (tmp_path / "emutest_run.yml").exists()
    assert len((tmp_path / "emutest_monitor.csv").read_text().splitlines()) == 1 + 2 * 2

    for i in range(2):
        parent_dat = tmp_path / f"emutest_parent_{i}.dat"
        child_dat = tmp_path / f"emutest_child_{i}.dat"
        assert count_events(parent_dat) == 400
        parent_ts = read_ts_csv(tmp_path / f"emutest_parent_{i}.ts.csv")
        child_ts = read_ts_csv(tmp_path / f"emutest_child_{i}.ts.csv")
        assert len(child_ts) == count_events(child_dat)

        # 正解: エミュレータが送ったイベントのトリガー番号
        parent_trig = emu.modules["parent"].sent_triggers[i][:len(parent_ts)]
        child_trig = emu.modules["child"].sent_triggers[i][:len(child_ts)]
        child_index = {t: j for j, t in enumerate(child_trig)}
        truth = {(k, child_index[t]) for k, t in enumerate(parent_trig) if t in child_index}

        result = match_events(parent_ts, child_ts)
        assert not set(result.pairs) - truth, result.summary()
        assert len(result.pairs) >= 0.98 * len(truth), result.summary()
