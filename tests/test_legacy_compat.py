"""新しいコードが旧コード (VME_EASIROC.py) と同じ書き込みを FPGA に送ることの確認。

実機の代わりにエミュレータに送り、RBCP の書き込み (アドレスとデータ) の列を比較する。
旧コードは手元の実機で動いていた実績があるので、これが一致すれば設定の送信は同じ。
"""

import contextlib
import io

import pytest

from conftest import ROOT
from easiroc.emulator import EmulatedModule
from easiroc.module import EasirocModule, MonitorChannel, ReadoutOptions

VME_EASIROC = pytest.importorskip("VME_EASIROC")


@pytest.fixture
def emulator(free_ports):
    udp, tcp = free_ports(2)
    module = EmulatedModule("emu", udp, tcp)
    yield module
    module.close()


def legacy(emulator, register_dir):
    with contextlib.redirect_stdout(io.StringIO()):
        return VME_EASIROC.VmeEasiroc("127.0.0.1", emulator.tcp_port, emulator.udp_port, register_dir)


def new(emulator, register_dir):
    return EasirocModule("emu", "127.0.0.1", ROOT / register_dir, ROOT / "yaml_common",
                         tcp_port=emulator.tcp_port, udp_port=emulator.udp_port)


def take_log(emulator):
    log = list(emulator.write_log)
    emulator.write_log.clear()
    return log


@pytest.mark.parametrize("register_dir", ["yaml_parent", "yaml_child"])
def test_configuration_writes_are_identical(emulator, register_dir):
    # 旧 GUI の connect() と .rc (setStpMode 0) が送っていた内容
    with contextlib.redirect_stdout(io.StringIO()):
        old = legacy(emulator, register_dir)
        for step in ("send_slow_control", "send_probe_register", "send_read_register",
                     "send_pedestal_suppression", "send_selectable_logic", "send_trigger_pla",
                     "send_trigger_width", "send_time_window", "send_usr_clk_out_register",
                     "send_trigger_values"):
            getattr(old, step)()
        old.send_stp_mode_register(0)
    old_log = take_log(emulator)

    module = new(emulator, register_dir)
    module.initialize()
    new_log = take_log(emulator)

    assert len(new_log) == len(old_log)
    for i, (a, b) in enumerate(zip(old_log, new_log)):
        assert a == b, f"write #{i}: old 0x{a[0]:08X} {a[1].hex()}  new 0x{b[0]:08X} {b[1].hex()}"


def test_daq_mode_status_register(emulator):
    with contextlib.redirect_stdout(io.StringIO()):
        old = legacy(emulator, "yaml_parent")
        old.send_adc, old.send_tdc, old.send_scaler, old.send_stp, old.new_format = True, False, True, True, True
        take_log(emulator)
        old.enter_daq_mode()
        old.exit_daq_mode()
    old_log = take_log(emulator)

    module = new(emulator, "yaml_parent")
    take_log(emulator)
    module.readout = ReadoutOptions(adc=True, tdc=False, scaler=True, stp=True)
    module.set_daq_mode(True)
    module.set_daq_mode(False)
    assert take_log(emulator) == old_log


def test_hv_and_monitor_adc(emulator):
    with contextlib.redirect_stdout(io.StringIO()):
        old = legacy(emulator, "yaml_parent")
        take_log(emulator)
        old.send_madc_control()
        old.send_hv_control(41.0)
        old.send_madc_control()
        old_hv = old.read_madc(3)
    old_log = take_log(emulator)

    module = new(emulator, "yaml_parent")
    take_log(emulator)
    module.set_hv(41.0)
    module._init_monitor_adc()
    new_hv = module._read_monitor_adc(MonitorChannel.HV)
    assert take_log(emulator) == old_log
    assert new_hv == pytest.approx(old_hv)
    assert new_hv == pytest.approx(41.0, abs=0.1)


def test_test_charge_injection(emulator):
    with contextlib.redirect_stdout(io.StringIO()):
        old = legacy(emulator, "yaml_parent")
        pattern = [0] * 32
        old.set_easiroc1_slow_control("DisablePA & In_calib_EN", pattern)
        pattern2 = [0] * 32
        pattern2[5] = 1
        old.set_easiroc2_slow_control("DisablePA & In_calib_EN", pattern2)
        take_log(emulator)
        old.send_slow_control()
    old_log = take_log(emulator)

    module = new(emulator, "yaml_parent")
    take_log(emulator)
    module.inject_test_charge_to(37)
    assert take_log(emulator) == old_log
