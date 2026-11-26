# VME-EASIROC DAQ (v2)

VME-EASIROC 2 台 (親機・子機、計 128 ch) で MPPC のデータを取る DAQ。

- **共通クロック・NIM モジュールは不要。** 親機・子機のイベントは、ファームウェアのイベント番号 (nev) と
  PC の受信時刻を使ってオフラインで対応付ける (下記「同期のしくみ」)
- GUI は Qt (PySide6)。1024x600 の画面に収まる。画面なしでもコマンドラインで全部できる
- Raspberry Pi 4 (64 bit OS) で動く。ハードウェアなしで試せるエミュレータ付き
- ファームウェア (ver. 2016-05-23 系) はそのまま。`.dat` の形式も旧版と同じなので、
  easiroc_decorder でそのまま読める

旧版 (`gui.py`, `Controller.py`, `VME_EASIROC.py` …) はまだ残してある。新版が実機で確認できたら削除する。

## 導入

```console
$ conda env create -f environment.yml
$ conda activate easiroc-daq
```

Raspberry Pi 4 では **64 bit 版** Raspberry Pi OS に [Miniforge](https://github.com/conda-forge/miniforge) を入れてから同じ手順。

## 使い方

```console
$ python -m easiroc gui                    # GUI
$ python -m easiroc status                 # ファームウェア版・HV・電流・温度 (設定は送らない)
$ python -m easiroc configure              # YAML の設定を全モジュールに送る
$ python -m easiroc hv parent 41.0         # HV をランプで変更
$ python -m easiroc hv-off                 # 全モジュールの HV を 0 V へ
$ python -m easiroc run --name zozan01 --events 1000 --files 0 --hv
                                           # 画面なしで測定 (Ctrl+C で今のファイルを閉じて終了)
$ python -m easiroc match --run data/zozan01   # 親機・子機の対応表を作る
```

ラズパイに ssh で入って長時間測定するときは `tmux` の中で `run` を使うと、接続が切れても止まらない。

### 設定ファイル

| ファイル | 内容 |
|---|---|
| `daq_config.yml` | 接続先 IP・読み出し項目 (旧 `.rc`)・HV・ランの設定 |
| `yaml_parent/`, `yaml_child/` | モジュールごとの EASIROC 設定・トリガー (旧版と同じ) |
| `yaml_common/` | 共通の EASIROC 設定・較正値 (旧版と同じ) |

親機は自分でトリガーを作り (`yaml_parent`: Trigger Mode 0)、子機は親機のトリガーで動く
(`yaml_child`: Trigger Mode 2)。これは旧版と同じ配線・設定。

### 出力ファイル (`data/`)

| ファイル | 内容 |
|---|---|
| `<ラン名>_parent_<i>.dat`, `<ラン名>_child_<i>.dat` | 生データ (旧版と同じ形式) |
| `<ラン名>_parent_<i>.ts.csv`, `..._child_<i>.ts.csv` | イベントごとの `event, nev, mono_ns` (PC 受信時刻) |
| `<ラン名>_match_<i>.csv` | `match` の結果: 対応する `parent_event, child_event` (decoder の eventID と同じ番号) |
| `<ラン名>_monitor.csv` | ファイルごとの HV・電流・温度 |
| `<ラン名>_run.yml` | ラン開始時の設定の記録 |

## 同期のしくみ (クロックなし)

象山データ (831 ファイル・約 8.2 万イベント) で確かめたこと:

- STP ワードの 1 つ目の下位 12 bit が **イベント番号 nev**。DAQ 開始で 0 に戻り、親機・子機で同じ値になる
  (99.7% のイベントは nev だけで対応が取れた)
- 残り 0.3% は、子機の nev がファイルの途中で 1 つずれていた (子機がイベントを落とした / 余分に数えた)

そこで各イベントの **PC 受信時刻** も記録し、「子機 nev = 親機 nev + k」の k をファイル全体で
受信時刻が最もよく合うように決める (`easiroc/sync.py`)。区別できないイベントは捨てる (統計にだけ使うので)。

確認結果:
- 象山データで、クロックの代わりに「クロック値 + 1 ms の揺らぎ」を受信時刻として使ったところ、
  クロックで取った対応と 99.99% 一致 (食い違いは同じ時刻にイベントが連発した箇所だけ)
- 乱数データで 0.01〜100 Hz、nev のずれを実データの 100 倍の頻度で起こしても取り違え 0 (`tests/test_sync.py`)

起動順も旧版から変えた: 子機を先に DAQ モードにし、最後に親機を動かす。止めるときは親機を先に止め、
子機は `child_drain_s` 秒だけ残りを読んでから止める。

## ハードウェアなしで試す

```console
$ python -m easiroc emulator --rate 5 --drop 0.001 --extra 0.001      # ターミナル 1
$ python -m easiroc --config daq_config.emulator.yml gui              # ターミナル 2
```

エミュレータは RBCP (UDP) とデータ (TCP) を真似る。HV の設定・読み返し、親機・子機の共通トリガー、
子機の取りこぼし・nev のずれも再現する。

## 予備の EASIROC (MPPC なし) で実機確認する手順

1. `python -m easiroc status` … 通信・ファームウェア版・温度が読めるか
2. `python -m easiroc configure` … 設定送信でエラーが出ないか
3. GUI の「詳細設定」でテスト電荷を入れる ch を選び、`events_per_file` を小さくしてラン
   (MPPC が無くても、テスト電荷やしきい値を下げたノイズでトリガーがかかる)
4. `python -m easiroc match --run data/<ラン名>` で対応付けを確認。
   最初の 1 回はクロックモジュールを付けたまま取り、クロック (ncycle, ntdc) による対応と比べると確実
5. **クロック入力を外しても nev が増え続けるか** を確認 (まだ未確認)

## テスト

```console
$ python -m pytest tests/
```

- `test_legacy_compat.py` … 旧コード (`VME_EASIROC.py`) と**同じ書き込み**を FPGA に送ることを、
  エミュレータ上で 1 書き込みずつ比較 (スロー制御・プローブ・PLA・DAQ モード・HV・モニタ ADC・テスト電荷)
- `test_sync.py` … 対応付けの精度
- `test_run_emulator.py` … エミュレータ 2 台を相手にしたラン全体

## コードの構成 (`easiroc/`)

| ファイル | 役割 |
|---|---|
| `rbcp.py` | SiTCP RBCP (UDP) 通信 |
| `slow_control.py` | レジスタ YAML → FPGA に送るバイト列 |
| `module.py` | モジュール 1 台の制御 (スロー制御・HV・モニタ ADC・DAQ モード) |
| `hv.py` | HV のランプと過電流時の停止 |
| `readout.py` | TCP 受信スレッド (`.dat` と `.ts.csv` を書く) |
| `run.py` | ラン制御 (起動順・停止・ファイル切り替え・モニタ記録) |
| `sync.py` | 親機・子機の対応付け |
| `session.py` | GUI・CLI 共通の操作 |
| `gui.py`, `cli.py` | 画面・コマンドライン |
| `emulator.py` | エミュレータ |

## 旧版からの主な変更

- DAQ 中も GUI が固まらない。STOP が効く (イベントの区切りで止まる)
- HV ランプは現在の電圧から始める (旧版は既に 41 V でも一度 0 V に落としていた)。過電流時は全工程で 0 V に
- 通信エラーで落ちたファイルは記録し、連続 `max_consecutive_errors` 回まで自動で次のファイルへ
- 旧データ形式 (`regacyDataFormat on`) は非対応。未実装だったコマンド (`fit`, `drawScaler`, `setInputDAC` など) は削除
- 別名の値が 0 のレジスタ (例: `NoC`, `Disable`) が YAML で無視されるバグを修正 (現在の設定では影響なし)

---
旧版: N. Chikuma 氏の Ruby ツールをもとに K. Kawade が Python に移植 (2025-07)。
