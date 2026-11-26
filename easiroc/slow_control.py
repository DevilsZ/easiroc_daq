"""EASIROC のレジスタ設定 YAML を読み込み、FPGA へ送るバイト列に変換する。

旧 ConfigLoader.py の移植。出力されるバイト列は旧コードと完全に同じになるように
してある (tests/test_legacy_compat.py で確認)。

YAML の構成 (旧来のものをそのまま使う):
    <module_dir>/RegisterValue.yml   … モジュール固有の EASIROC 設定・トリガー設定
    <module_dir>/TriggerPLA.yml      … トリガー PLA
    <common_dir>/RegisterAttribute.yml, RegisterValueAlias.yml, DefaultRegisterValue.yml,
                 InputDAC.yml, PedestalSuppression.yml, Calibration.yml
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

SLOW_CONTROL_BYTES = 57  # 1 チップ分のスロー制御ビット列 (456 bit)
PROBE_BYTES = 20  # 1 チップ分のプローブレジスタ (160 bit)
NO_CHANNEL = -1

PROBE_TYPES = ("Out_PA_HG", "Out_PA_LG", "Out_ssh_HG", "Out_ssh_LG", "Out_fs")
SELECTABLE_LOGIC_PATTERNS = {
    "Or32u": 1, "Or32d": 2, "Or64": 3, "Or32And": 4, "Or16And": 5,
    "And32u": 6, "And32d": 7, "And64": 8, "And32Or": 9,
}
USR_CLK_OUT = {
    "OFF": 0, "ON": 1, "1Hz": 2, "10Hz": 3, "100Hz": 4,
    "1kHz": 5, "10kHz": 6, "100kHz": 7, "3MHz": 8,
}
TRIGGER_PLA_KEYS = {
    "Cmd", "Channel", "C_moni1", "C_moni2",
    "AndLogicCh1x", "AndLogicCh2x", "OrLogicCh1x", "OrLogicCh2x",
}


class ConfigError(ValueError):
    """YAML 設定の内容が不正なときに送出する。"""


def _load_yaml(path: Path) -> Any:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ConfigError(message)


def _ns_value(text: str) -> int:
    """'4095ns' のような文字列から数値部分を取り出す。"""
    return int(str(text).removesuffix("ns"))


# ---------------------------------------------------------------------------
# ビット詰めの基本操作
# ---------------------------------------------------------------------------

def reverse_bits(value: int, n_bits: int) -> int:
    """n_bits 幅の値のビット順を反転する (LSB <-> MSB)。"""
    result = 0
    for i in range(n_bits):
        if value & (1 << i):
            result |= 1 << (n_bits - 1 - i)
    return result


def put_bits(buffer: list[int], value: int, n_bits: int, position: int) -> None:
    """8 bit 配列 buffer の position ビット目から n_bits ビット分に value を書く。

    value の bit i が通し番号 position + i のビットに入る (リトルエンディアン順)。
    """
    for i in range(n_bits):
        byte_index, bit = divmod(position + i, 8)
        if (value >> i) & 1:
            buffer[byte_index] |= 1 << bit
        else:
            buffer[byte_index] &= ~(1 << bit)


def _to_wire_order(buffer: list[int]) -> list[int]:
    """FPGA が期待する並び (各バイトのビット反転 + バイト順反転) に直す。"""
    return [reverse_bits(b, 8) for b in buffer][::-1]


# ---------------------------------------------------------------------------
# 設定本体
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TriggerPla:
    cmd: int
    channel: int
    c_moni1: int
    c_moni2: int
    and_logic_ch1x: list[int]
    and_logic_ch2x: list[int]
    or_logic_ch1x: list[int]
    or_logic_ch2x: list[int]


class RegisterSettings:
    """1 台の VME-EASIROC モジュール (EASIROC チップ 2 個) 分の設定。"""

    def __init__(self, module_dir: str | Path, common_dir: str | Path):
        self.module_dir = Path(module_dir)
        self.common_dir = Path(common_dir)
        common = self.common_dir

        self.attributes: list[tuple[str, dict]] = [
            (name, attr) for name, attr in _load_yaml(common / "RegisterAttribute.yml")
        ]
        self.aliases: dict[str, dict] = _load_yaml(common / "RegisterValueAlias.yml")
        defaults: dict = _load_yaml(common / "DefaultRegisterValue.yml")
        values: dict = _load_yaml(self.module_dir / "RegisterValue.yml")
        input_dac: dict = _load_yaml(common / "InputDAC.yml")
        self.pedestal_suppression: dict = _load_yaml(common / "PedestalSuppression.yml")
        pla: dict = _load_yaml(self.module_dir / "TriggerPLA.yml")
        self.calibration: dict = _load_yaml(common / "Calibration.yml")

        self._validate_structure(values)
        for chip in ("EASIROC1", "EASIROC2"):
            self._validate_register_names(values[chip])
        self._resolve_same(values)
        self._resolve_aliases(defaults)
        self._resolve_aliases(values["EASIROC1"])
        self._resolve_aliases(values["EASIROC2"])
        for chip in ("EASIROC1", "EASIROC2"):
            self._validate_register_values(values[chip])

        # チップごとのスロー制御値 = デフォルト ← RegisterValue ← InputDAC の順に上書き
        self.chip_registers: list[dict] = []
        for chip in ("EASIROC1", "EASIROC2"):
            regs = copy.deepcopy(defaults)
            regs.update({k: v for k, v in values[chip].items() if k in regs})
            regs.update({k: v for k, v in input_dac[chip].items() if k in regs})
            self.chip_registers.append(regs)

        self.probe = [
            (values["Probe 1"], values["Probe Channel 1"]),
            (values["Probe 2"], values["Probe Channel 2"]),
        ]
        self.high_gain_channel = [values["High Gain Channel 1"], values["High Gain Channel 2"]]
        self.selectable_logic: dict = values["SelectableLogic"]
        self.time_window_ns: int = _ns_value(values["TimeWindow"])
        self.usr_clk_out: str = values["UsrClkOut"]
        self.trigger: dict = values["Trigger"]
        self.trigger_pla = TriggerPla(
            cmd=pla["Cmd"], channel=pla["Channel"], c_moni1=pla["C_moni1"], c_moni2=pla["C_moni2"],
            and_logic_ch1x=pla["AndLogicCh1x"], and_logic_ch2x=pla["AndLogicCh2x"],
            or_logic_ch1x=pla["OrLogicCh1x"], or_logic_ch2x=pla["OrLogicCh2x"],
        )

        self._validate_probe_and_read_register()
        self._validate_pedestal_suppression()
        self._validate_trigger_pla(pla)
        self._validate_selectable_logic()
        self._validate_misc()
        self._validate_calibration()

    # ---- 変換 (FPGA へ送るバイト列) ------------------------------------------

    def slow_control_bytes(self, chip: int) -> list[int]:
        """chip (0 or 1) のスロー制御ビット列 57 byte。"""
        regs = self.chip_registers[chip]
        buffer = [0] * SLOW_CONTROL_BYTES
        position = 0
        for name, attr in self.attributes:
            value = regs[name]
            for element in value if isinstance(value, list) else [value]:
                position = self._put_register(buffer, element, attr, position)
        return _to_wire_order(buffer)

    @staticmethod
    def _put_register(buffer: list[int], value: int, attr: dict, position: int) -> int:
        n_bits = attr["Bits"]
        if attr.get("BitOrder") == "MSBtoLSB":
            value = reverse_bits(value, n_bits)
        if attr["ActiveLow"]:
            value ^= (1 << n_bits) - 1
        put_bits(buffer, value, n_bits, position)
        return position + n_bits

    def probe_bytes(self, chip: int) -> list[int]:
        """chip (0 or 1) のプローブレジスタ 20 byte。チャンネル指定がなければ全 0。"""
        probe_type, channel = self.probe[chip]
        local_ch = channel - 32 * chip
        if channel == NO_CHANNEL or not 0 <= local_ch <= 31:
            return [0] * PROBE_BYTES
        bit = {
            "Out_PA_HG": local_ch * 2,
            "Out_PA_LG": local_ch * 2 + 1,
            "Out_ssh_HG": 64 + local_ch * 2,
            "Out_ssh_LG": 64 + local_ch * 2 + 1,
            "Out_fs": 128 + local_ch,
        }[probe_type]
        buffer = [0] * PROBE_BYTES
        put_bits(buffer, 1, 1, bit)
        return _to_wire_order(buffer)

    def read_register(self, chip: int) -> int:
        """chip (0 or 1) の High Gain 読み出しチャンネル (チップ内番号)。無効なら -1。"""
        channel = self.high_gain_channel[chip]
        local_ch = channel - 32 * chip
        if channel == NO_CHANNEL or not 0 <= local_ch <= 31:
            return NO_CHANNEL
        return local_ch

    def pedestal_suppression_words(self) -> list[int]:
        return list(self.pedestal_suppression["HG"]) + list(self.pedestal_suppression["LG"])

    def selectable_logic_bytes(self) -> list[int]:
        data = [0] * 11
        pattern = self.selectable_logic["Pattern"].split("_")
        if pattern[0] == "OneCh":
            data[0] = 0
            data[1] = int(pattern[1])
        else:
            data[0] = SELECTABLE_LOGIC_PATTERNS.get(pattern[0], 0)
        data[2] = self.selectable_logic["HitNum Threshold"]
        for ch in self._and_channels():
            if 0 <= ch < 64:
                data[10 - ch // 8] |= 1 << (ch % 8)
        return data

    def _and_channels(self) -> list[int]:
        channels = self.selectable_logic["And Channels"]
        if isinstance(channels, int):
            return [channels]
        return [int(c) for c in str(channels).split()]

    def trigger_width_byte(self) -> int:
        width = self.trigger["Width"]
        if width == "raw":
            return 0
        return (_ns_value(width) - 38) // 8

    def trigger_mode(self) -> int:
        return self.trigger["Mode"]

    def trigger_delays(self) -> list[int]:
        """[DelayTrigger, DelayHold, DelayL1Trig]。-1 はファームウェアのデフォルト値。"""
        defaults = (35, 8, 13)
        keys = ("DelayTrigger", "DelayHold", "DelayL1Trig")
        return [d if (d := int(self.trigger[k])) != -1 else default
                for k, default in zip(keys, defaults)]

    def usr_clk_out_code(self) -> int:
        return USR_CLK_OUT.get(self.usr_clk_out, 0)

    # ---- 実行中の変更 ----------------------------------------------------------

    def set_chip_register(self, chip: int, name: str, value: Any) -> None:
        """スロー制御値を 1 つ書き換える (テスト電荷入力の切り替えなどに使う)。"""
        _require(name in self.chip_registers[chip], f"unknown register name: {name}")
        self.chip_registers[chip][name] = value

    # ---- 前処理 ----------------------------------------------------------------

    @staticmethod
    def _resolve_same(values: dict) -> None:
        """EASIROC2 で 'same' と書かれた値を EASIROC1 からコピーする。"""
        for name, value in values["EASIROC2"].items():
            if value == "same":
                values["EASIROC2"][name] = values["EASIROC1"][name]

    def _resolve_aliases(self, registers: dict) -> None:
        """'100fF' や 'Enable' のような別名を数値に置き換える。"""
        for name, value in registers.items():
            if not isinstance(value, str):
                continue
            table = self.aliases.get(name, {})
            # 旧コードは別名の値が 0 のとき置き換えずに残していたバグがあったので、
            # ここでは「存在するか」で判定する。
            _require(value in table, f"unknown value '{value}' for register '{name}'")
            registers[name] = table[value]

    # ---- 検証 ------------------------------------------------------------------

    @staticmethod
    def _validate_structure(values: dict) -> None:
        expected = {
            "EASIROC1": dict, "EASIROC2": dict,
            "Probe 1": str, "Probe Channel 1": int, "Probe 2": str, "Probe Channel 2": int,
            "High Gain Channel 1": int, "High Gain Channel 2": int,
            "SelectableLogic": dict, "TimeWindow": str, "UsrClkOut": str, "Trigger": dict,
        }
        _require(isinstance(values, dict), "RegisterValue.yml: top level must be a mapping")
        for key, typ in expected.items():
            _require(key in values, f"RegisterValue.yml: '{key}' is missing")
            _require(isinstance(values[key], typ),
                     f"RegisterValue.yml: '{key}' must be {typ.__name__}")

    def _validate_register_names(self, registers: dict) -> None:
        known = {name for name, _ in self.attributes}
        unknown = set(registers) - known
        _require(not unknown, f"unknown register names: {sorted(unknown)}")

    def _validate_register_values(self, registers: dict) -> None:
        attributes = dict(self.attributes)
        for name, value in registers.items():
            attr = attributes[name]
            max_value = (1 << attr["Bits"]) - 1
            elements = value if "Array" in attr else [value]
            if "Array" in attr:
                _require(isinstance(value, list), f"{name} must be a list")
            for v in elements:
                _require(isinstance(v, int), f"{name} must be an integer")
                _require(0 <= v <= max_value, f"{name} must be between 0 and {max_value}")

    def _validate_probe_and_read_register(self) -> None:
        for chip, (probe_type, channel) in enumerate(self.probe):
            _require(probe_type in PROBE_TYPES, f"Probe {chip + 1} must be one of {PROBE_TYPES}")
            low, high = 32 * chip, 32 * chip + 31
            _require(channel == NO_CHANNEL or low <= channel <= high,
                     f"Probe Channel {chip + 1} must be {low}..{high} or -1")
        for chip, channel in enumerate(self.high_gain_channel):
            low, high = 32 * chip, 32 * chip + 31
            _require(channel == NO_CHANNEL or low <= channel <= high,
                     f"High Gain Channel {chip + 1} must be {low}..{high} or -1")

    def _validate_pedestal_suppression(self) -> None:
        ped = self.pedestal_suppression
        _require(isinstance(ped, dict) and sorted(ped) == ["HG", "LG"],
                 "PedestalSuppression.yml must have HG and LG")
        for gain in ("HG", "LG"):
            _require(len(ped[gain]) == 64, f"PedestalSuppression {gain} must have 64 values")
            _require(all(0 <= th <= 4095 for th in ped[gain]),
                     "PedestalSuppression threshold must be 0..4095")

    @staticmethod
    def _validate_trigger_pla(pla: dict) -> None:
        _require(set(pla) == TRIGGER_PLA_KEYS, f"TriggerPLA.yml must have keys {sorted(TRIGGER_PLA_KEYS)}")
        _require(len(pla["AndLogicCh1x"]) == 16 and len(pla["AndLogicCh2x"]) == 16,
                 "TriggerPLA AndLogicCh*x must have 16 values")
        _require(len(pla["OrLogicCh1x"]) == 4 and len(pla["OrLogicCh2x"]) == 4,
                 "TriggerPLA OrLogicCh*x must have 4 values")
        _require(pla["Cmd"] == 0x80 or 0 <= pla["Cmd"] <= 8, "TriggerPLA Cmd must be 0..8 or 0x80")
        for key in ("Channel", "C_moni1", "C_moni2"):
            _require(0 <= pla[key] <= 63, f"TriggerPLA {key} must be 0..63")

    def _validate_selectable_logic(self) -> None:
        logic = self.selectable_logic
        for key in ("Pattern", "HitNum Threshold", "And Channels"):
            _require(key in logic, f"SelectableLogic: '{key}' is missing")
        pattern = str(logic["Pattern"]).split("_")
        _require(pattern[0] == "OneCh" or pattern[0] in SELECTABLE_LOGIC_PATTERNS,
                 f"SelectableLogic Pattern '{logic['Pattern']}' is unknown")
        if pattern[0] == "OneCh":
            _require(len(pattern) == 2 and pattern[1].isdigit() and 0 <= int(pattern[1]) <= 63,
                     "SelectableLogic Pattern 'OneCh_#' must be 0..63")
        threshold = logic["HitNum Threshold"]
        _require(isinstance(threshold, int) and 0 <= threshold <= 64,
                 "SelectableLogic HitNum Threshold must be 0..64")
        channels = logic["And Channels"]
        if isinstance(channels, int):
            _require(-1 <= channels <= 63, "SelectableLogic And Channels must be 0..63 or -1")
        else:
            for c in str(channels).split():
                _require(c.isdigit() and 0 <= int(c) <= 63,
                         "SelectableLogic And Channels must be 0..63 or -1")

    def _validate_misc(self) -> None:
        _require(0 <= self.time_window_ns <= 4095, "TimeWindow must be 0ns..4095ns")
        _require(self.usr_clk_out in USR_CLK_OUT, f"UsrClkOut must be one of {list(USR_CLK_OUT)}")
        mode = self.trigger["Mode"]
        _require(isinstance(mode, int) and 0 <= mode <= 7, "Trigger Mode must be 0..7")
        for key in ("DelayTrigger", "DelayHold", "DelayL1Trig"):
            delay = self.trigger[key]
            _require(delay == -1 or 1 <= delay <= 253, f"Trigger {key} must be -1 or 1..253")
        width = self.trigger["Width"]
        _require(width == "raw" or 40 <= _ns_value(width) <= 800,
                 "Trigger Width must be 'raw' or 40ns..800ns")

    def _validate_calibration(self) -> None:
        cal = self.calibration
        _require("HVControl" in cal and "MonitorADC" in cal,
                 "Calibration.yml must have HVControl and MonitorADC")
        for key in ("HV", "HVOffset", "Current", "InputDac", "Temperature"):
            _require(key in cal["MonitorADC"], f"Calibration MonitorADC.{key} is missing")
        _require(len(cal["HVControl"]) == 2, "Calibration HVControl must be [slope, offset]")
