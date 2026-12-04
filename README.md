# 長期安定配当株 自動抽出システム
## セットアップガイド

---

## 📁 ファイル構成

```
dividend-system/
├── annual_select.py          # 【年1回】全銘柄スキャン・Final7選定
├── monthly_monitor.py        # 【月末】7社監視・異常アラート・上方修正の月次まとめ
├── price_refresh.py          # 月次監視用：株価連動指標を現在株価で再計算（案A-1）
├── trade_timing.py           # Final7入れ替え時・除外候補の売買タイミング判定
├── check_last_trading_day.py # 月末監視ガード（当月の最終取引日判定）
├── revision_watch.py         # 【平日】業績予想の上方修正ウォッチ
├── sell_review.py            # 売り時判定エンジン（自動売却はしない）
├── llm_reviewer.py           # sell_review用の定性レビュー生成（ローカルLLM）
├── email_config.py           # メール設定（自分で作成・git対象外）
├── jquants_config.py         # J-Quants APIキー（自分で作成・git対象外）
├── jquants_config.example.py # 上記のテンプレート
├── jquants_key.py            # APIキー読み込みの共通関数（全スクリプトがこれを使う）
├── data_j.xlsx               # JPX上場銘柄ファイル（JPXサイトからDL）
├── deploy/                   # systemd ユニット（omni-2026 用）
│   ├── dividend-monthly.service / .timer   # 月末最終取引日 18:00 に monthly_monitor
│   └── revision-watch.service / .timer     # 平日 19:10 に revision_watch
├── stock_ml/                 # 株価予測の実験コード（predict_stock / predict_minmax 等）
├── validation/               # 売買ルールの統計検証ツール（下記「検証ツール」参照）
└── output/                   # 結果ファイル（自動生成・git対象外）
    ├── annual_result.xlsx      # 年次選定結果（4シート構成）
    │     ├── Final7              # 選定7社（異常銘柄は黄色警告表示）
    │     ├── AllCandidates       # 全正常候補銘柄
    │     ├── DataCheck_要確認    # データ品質要確認銘柄
    │     └── AnomalyReport       # Isolation Forest異常検知レポート
    ├── final7.json             # 月次監視用・選定結果
    │                             （連続異常時はexclusion_candidate付与）
    ├── final7_prev.json        # 前月のFinal7（入れ替え検出用）
    ├── monitor_log.xlsx        # 月次監視ログ（累積）
    ├── revision_state.json     # 上方修正ウォッチ：銘柄別の直近会社予想
    ├── revision_log.csv        # 上方修正ウォッチ：検出履歴
    └── feature_importance.png  # 特徴量重要度グラフ（annual実行時生成）
```

---

## 🖥️ 動作環境

| 項目 | 推奨 |
|------|------|
| OS | Ubuntu 24.04（本番: omni-2026）/ macOS |
| Python | 3.10 以上（本番は .venv の 3.12） |
| メモリ | 4GB以上（全銘柄スキャン時） |
| ネット | 必須（yfinance・J-Quants APIアクセス） |

---

## ⚙️ セットアップ手順

### 1. Pythonのインストール確認
```bash
python3 --version
# Python 3.10.x などと表示されればOK
```

---

### 2. 必要ライブラリのインストール
```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install jpholiday     # 月末ガード用（requirements未記載の場合）
```

| ライブラリ | 用途 |
|-----------|------|
| yfinance | Yahoo! Financeから株価・配当データ取得 |
| pandas | データ集計・DataFrame処理 |
| openpyxl | Excelファイルの読み書き・セル色付け |
| tqdm | プログレスバー表示 |
| scikit-learn | Isolation Forest異常検知・特徴量重要度分析 |
| matplotlib | 特徴量重要度グラフ出力 |
| jquantsapi | J-Quants API（株式分割検出・決算短信／業績予想修正の取得） |
| jpholiday | 日本の祝日判定（月末最終取引日ガード） |

日本語フォント（feature_importance.png文字化け防止）：
```bash
sudo apt install fonts-ipafont -y && fc-cache -fv
```

---

### 3. JPX上場銘柄ファイルの取得
1. https://www.jpx.co.jp/markets/statistics-equities/misc/01.html を開く
2. 「上場銘柄一覧」の **Excelファイル** をダウンロード
3. ダウンロードした `data_j.xlsx` をプロジェクトフォルダに置く

---

### 4. J-Quants APIキーの設定
J-Quants API（**Lightプラン**）を、株式分割検出と業績予想修正の取得に使用。
Lightプランで取得できる財務・株価データは過去5年分（Standard 10年、Premium 20年）。

1. https://jpx-jquants.com にアクセスしてアカウント登録
2. ダッシュボードの **[API Keys]** 画面でAPIキーを発行
3. テンプレートをコピーして `jquants_config.py` を作り、キーを記入：

```bash
cp jquants_config.example.py jquants_config.py && chmod 600 jquants_config.py
nano jquants_config.py     # JQUANTS_API_KEY = "発行したキー"
```

- 全スクリプト（annual_select / revision_watch / stock_ml / validation）は `jquants_key.py` 経由で読む
- 読み込み順：環境変数 `JQUANTS_API_KEY` → `jquants_config.py`
- `jquants_config.py` は .gitignore で除外済み。**キーをコードに直書きしないこと**

> 経緯：2026-10 にキーが annual_select.py に直書きされたまま公開リポジトリ上で露出していたため、
> リポジトリを Private 化・キーを再発行し、設定ファイル方式に移行した（`migrate_jquants_key.py` は移行用の1回限りのスクリプト）。

> J-Quantsが取得できない場合、株式分割検出はyfinanceにフォールバックします。

---

### 5. email_config.py の作成（メール通知を使う場合）
プロジェクトフォルダに `email_config.py` を新規作成して以下を記入（.gitignore で除外済み）：

```python
SMTP_SERVER   = "smtp.gmail.com"
SMTP_PORT     = 587
EMAIL_ADDRESS = "your_address@gmail.com"
EMAIL_PASSWORD = "xxxx xxxx xxxx xxxx"   # Gmailアプリパスワード
TO_EMAIL      = "your_address@gmail.com"
```

> **宛先の注意（2026-12）：** `TO_EMAIL` を送信元（`EMAIL_ADDRESS`）と同じにすると、Gmail では「自分宛て」の送信済みメール扱いになり、
> 自動転送の対象になりません。転送先でまとめて受け取る場合は、`TO_EMAIL` に最終的に読む受信箱のアドレスを直接指定してください。

> **Gmailアプリパスワードの取得方法**
> 1. Googleアカウント → セキュリティ → 2段階認証をON
> 2. 「アプリパスワード」を検索 → 新しいパスワードを生成
> 3. 生成された16桁を `EMAIL_PASSWORD` に貼り付ける

※ 作成しない場合はメール送信がスキップされ、コンソールに結果が表示されます。

---

### 6. 自動実行（systemd タイマー, omni-2026）
```bash
sudo cp deploy/*.service deploy/*.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now dividend-monthly.timer revision-watch.timer
systemctl list-timers dividend-monthly.timer revision-watch.timer
```

| タイマー | 実行 | 内容 |
|---------|------|------|
| dividend-monthly.timer | 毎月24〜31日 18:00 起動、`check_last_trading_day.py` が最終取引日のみ通す | monthly_monitor.py |
| revision-watch.timer | 平日 19:10（J-Quants 18:00 更新後） | revision_watch.py --mail |

ログ確認: `journalctl -u dividend-monthly.service -n 50` / `journalctl -u revision-watch.service -n 20`

### 7. 複数PCでの運用（Syncthing）
- プロジェクトフォルダは Syncthing で3台（omni-2026 / Mac mini / MacBook Air）に同期している。
- **タイマーによる自動実行は omni-2026 だけ**で有効にする。他のPCで有効にすると、同じメールが重複して送られる。
- `output/`（ログ・final7.json）も同期されるため、他のPCで本番用スクリプトを手動実行しない。検証は `validation/` で行う。
- `email_config.py`・`jquants_config.py` も同期されるが、git には含めない（.gitignore 済み）。

---

## 🚀 実行方法

### 年1回（4月1日推奨 ※休日の場合は翌営業日）
```bash
.venv/bin/python annual_select.py
```
- 全プライム銘柄をスキャン（2〜3時間かかる場合あります）
- `output/annual_result.xlsx`（4シート）と `output/final7.json` が生成される
- `output/feature_importance.png` に特徴量重要度グラフを出力
- Final7に異常検知銘柄がある場合、Excelで**黄色背景・赤太字**で警告表示
- `exclusion_candidate: true` の銘柄は Final7 選定から除外される（メッセージ表示）

### 月末（毎月の最終取引日・タイマーで自動）
```bash
.venv/bin/python monthly_monitor.py
```
- 7社のみチェックするので **数分で完了**
- 株価連動指標（利回り・PBR等）を現在株価で再計算してから月次Isolation Forestを実行
- 月次スコアを `monitor_log.xlsx` に記録（同日再実行時は当日分を置き換え）
- 異常なし時もスコアサマリーをメール送信（毎月スコアを確認可能）
- 異常がある場合はアラートメールを送信
- 当月の業績予想上方修正（AllCandidates対象）の一覧をメールに添付

### 平日（タイマーで自動）
```bash
.venv/bin/python revision_watch.py --mail
```
- 前回確認日以降の開示を取得し、上方修正があればメール通知（詳細は下記）

---

## 📊 アラート条件（monthly_monitor.py）

| 条件 | 閾値 | 意味 |
|------|------|------|
| 配当大幅減 | 前年比 -20% 以上 | 減配が大きい |
| 株価大幅下落 | 選定時比 -30% 以上 | 財務悪化の可能性 |
| 配当停止 | 配当データなし | 無配転落 |
| 上場廃止 | 株価データなし | 上場廃止・取引停止 |

> 閾値は `monthly_monitor.py` 上部の設定値で変更できます。
> これらは明示ルールのレイヤーで、Isolation Forest（下記）とは独立に判定されます。

---

## 🤖 機械学習機能

### Isolation Forest 異常検知（annual・monthly共通）

#### 【改良10】業種別相対評価（2026-06 実装）

旧実装では全銘柄を同一のIsolation Forestで評価していたため、  
電力・金融・不動産・自動車など業種特有の財務構造（高負債比率・低ROE等）が  
「異常」として誤判定される問題があった。

改良後の動作：
```
1. 業種グループ内でIsolation Forestを実行（業種内相対評価）
2. サンプル数 < MIN_SECTOR_SAMPLES（10件）の業種は
   全体モデルのスコアをフォールバックとして使用
3. annual・monthlyとも同じ設計を適用
```

| 設定値 | デフォルト | 内容 |
|--------|-----------|------|
| `MIN_SECTOR_SAMPLES` | 10 | 業種別モデルを使う最小サンプル数 |

#### スコアリング特徴量

| 特徴量 | annual | monthly |
|--------|--------|---------|
| 利回り%（3年平均） | ✅ | ✅（現在株価で再計算） |
| 配当性向%（複数年平均） | ✅ | ✅ |
| ROE%（複数年平均） | ✅ | ✅ |
| DOE% | ✅ | ✅ |
| PBR | ✅ | ✅（現在株価で再計算） |
| 理論利回り% | ✅ | ✅（現在株価で再計算） |
| 実質PBR倍率 | ✅ | ✅（現在株価で再計算） |
| 売上成長率% | ✅ | ✅ |
| 負債比率 | ✅ | ✅ |

> **2026-08 案A / 2026-10 案A-1：** 月次特徴量から「株価変化率%・配当変化率%」を除外。
> 背景母集団（AllCandidates）では0固定にせざるを得ず、選定日からの時間経過で
> Final7全社が異常側へドリフトする構造的誤検知（2026-08に全7社が除外候補化）の原因だったため。
> 代わりに `price_refresh.py` で背景も含め株価連動4指標を現在株価で再計算する。
> 株価取得の成功率が不足する月はスコアリングを中止し、`flag=0`（判定不能）とする。

**anomaly_score**：低いほど異常度が高い（参考値。固定閾値による判定は廃止）  
**anomaly_flag**：-1 = 異常、1 = 正常、0 = 判定不能

### 連続異常による除外候補フラグ

```
monthly_monitor.py 実行
    ↓
前回ログと比較：monthly_anomaly_flag が 2回連続 -1（モデル自身の外れ値判定）
    ※ flag=0（判定不能）は連続判定に数えない
    ↓ YES
final7.json に exclusion_candidate: true を付与
    ↓
メールで「次回年次選定除外候補」として通知（trade_timing による売りタイミングも併記）
    ↓
翌年の annual_select.py 実行時、select_final7() が除外（事前に目視確認推奨）
```

> 連続異常が解消された場合、フラグは自動でリセットされます。
> 誤フラグの一括解除: `reset_exclusion_flags.py`（final7.json のバックアップを自動作成）

### 特徴量重要度グラフ（feature_importance.png）

annual実行時に `output/feature_importance.png` を生成。  
総合点上位30%と下位30%を疑似ラベルとしてRandomForestで重要度を算出。  
現在の固定重みが実データに照らして妥当かを確認するために使用する。

---

## 📈 業績予想の上方修正ウォッチ（revision_watch.py, 2026-10 追加）

AllCandidates の銘柄について、J-Quants `/fins/summary`（決算短信・業績予想修正）から
**会社予想の営業利益が前回予想から +10% 以上引き上げられた開示**を検出して通知する。
営業利益の項目がない銘柄（銀行等）は経常利益で判定。Final7 の -10% 以上の下方修正も通知。

- 日付指定で取得するため、1日1回のAPI呼び出し（Lightプランで十分）
- 状態（決算期別の直近会社予想）は `output/revision_state.json`。初回は `validation/fins10/`（または `fins/`）から自動構築
- 検出履歴は `output/revision_log.csv`。同じ開示を重複通知しない
- 判定ロジックは `validation/event_study.py` と同一（過去6ヶ月の照合で199件中198件一致）

### 使い方の位置づけ（検証結果より）

| 期間 | 3ヶ月の超過リターン（同日の無作為買い比） | p値 |
|------|------|------|
| 2021-10〜2026-10 | +1.43% | 0.0005 |
| 2016-10〜2021-10（追試・未使用データ） | +0.67% | 0.018 |

- 効果は2期間とも有意だが小さく、時期による変動もある。**勝率は5割未満**（平均は一部の大幅上昇に依存）
- 効果の多くは開示後20営業日以内に出る → 日次通知の理由
- **単独の売買シグナルではなく、候補銘柄を買う・買い増すタイミングの参考情報**として扱う
- 修正率が極端な銘柄（例: +500%）は会計変更等の特殊要因がないか確認

| 設定値 | デフォルト | 内容 |
|--------|-----------|------|
| `TH` | 0.10 | 修正率の閾値（検証と同じ値。変更する場合は再検証すること） |

---

## 🧪 検証ツール（validation/）

売買ルールが「偶然より本当に優れているか」を先読みなしで判定するためのツール。
価格・財務データと結果は容量が大きいため git 対象外。

| スクリプト | 内容 |
|-----------|------|
| `fetch_prices.py` | AllCandidates の日足OHLC（2005年〜, 調整済み）を yfinance で `validation/prices/` に取得 |
| `fetch_fins.py` | J-Quants の決算短信サマリーを銘柄別に `validation/fins/` に取得（`--out fins10 --interval 1.1` で別フォルダ） |
| `strategy_validator.py` | ウォークフォワード（5年学習→1年検証）＋同件数のランダム売買1000回と比較 |
| `event_study.py` | ルール固定のイベントスタディ（上方修正・下方修正・強気予想）。`--start/--end` で判定期間を指定 |

```bash
.venv/bin/python validation/fetch_prices.py
.venv/bin/python validation/strategy_validator.py --csv-dir validation/prices --out validation/results
.venv/bin/python validation/fetch_fins.py
.venv/bin/python validation/event_study.py
```

### 2026-10 の検証結論
- **FFT周期検出・5年レンジ下限からの反転・12-1ヶ月モメンタム**：いずれもランダム売買と有意差なし（モメンタムはむしろ劣後）
- 最適化された出口条件はほぼ常に「利確50%・損切20%・保有12ヶ月」＝短期売買より長期保有が有利
- **業績予想の上方修正**のみ2期間で有意 → revision_watch.py として実装
- 注意：銘柄群は「現在15年連続配当の銘柄」のため絶対リターンは過大（生存者バイアス）。比較はランダム売買との相対値で行う

---

## 📅 推奨運用カレンダー

```
平日 19:10    → revision_watch（自動）上方修正があればメール
               → 候補銘柄の購入・買い増し時期の参考にする
4月1日        → annual_select.py を実行（年次選定・株購入判断）
               → feature_importance.png で重みの妥当性を確認
               → Final7の黄色警告銘柄を目視確認
毎月末        → monthly_monitor（自動）月次監視
               → メールのスコアサマリー・当月の上方修正一覧を確認
アラートあり  → メールを確認してアクションを検討
連続異常通知  → exclusion_candidate銘柄を翌年選定から除外するか判断
翌年4月       → annual_select.py を再実行（リスト更新）
```

---

## 🔧 主要設定値一覧

### annual_select.py

| 変数 | デフォルト | 内容 |
|------|-----------|------|
| `YEARS` | 15 | 連続配当チェック年数 |
| `AVG_YEARS` | 3 | 利回り・ROE・配当性向の平均年数 |
| `SPLIT_WATCH_MONTHS` | 3 | 株式分割警戒月数 |
| `ANOMALY_CONTAMINATION` | 0.05 | 異常の想定割合（5%） |
| `EXPORT_FEATURE_IMPORTANCE` | True | 特徴量重要度PNG出力フラグ |

### monthly_monitor.py

| 変数 | デフォルト | 内容 |
|------|-----------|------|
| `DIV_DROP_THRESHOLD` | -0.20 | 配当減アラート閾値（-20%） |
| `PRICE_DROP_THRESHOLD` | -0.30 | 株価下落アラート閾値（-30%） |
| `ANOMALY_FEATURES_MONTHLY` | ファンダ9指標 | 月次異常検知の特徴量（案A） |

> `ANOMALY_SCORE_THRESH`（-0.50）は 2026-08 に廃止。連続異常は flag=-1 の2回連続で判定。

### revision_watch.py

| 変数 | デフォルト | 内容 |
|------|-----------|------|
| `TH` | 0.10 | 上方修正・下方修正の閾値 |
| `API_INTERVAL` | 1.1 | API呼び出し間隔（秒, Light: 60回/分） |

---

## 🔮 今後の改良候補（TODO）

### ~~1. 業種別平均指標による相対評価~~ ✅ 完了（2026-06 改良10）

### ~~2. select_final7()へのexclusion_candidate除外ロジック組み込み~~ ✅ 完了
除外前のメール通知と目視確認を推奨。

### ~~3. anomaly閾値（ANOMALY_SCORE_THRESH）の再検討~~ ✅ 解消（2026-08 案A / 2026-10 案A-1）
固定閾値を廃止し、モデル自身の flag=-1 の2回連続で判定する方式に変更。

### ~~4. feature_importance.pngの日本語フォント~~ ✅ 完了

### ~~5. J-Quants APIキーのコード外への移動~~ ✅ 完了（2026-10）
`jquants_config.py`（git対象外）＋共通関数 `jquants_key.py` に統一。

### 6. 上方修正ウォッチの効果の事後確認
**方針：** `revision_log.csv` の検出銘柄について、3ヶ月後の超過リターンを定期的に集計し、
検証時の効果（+0.7〜1.4%）が運用でも続いているか確認する。

### 7. 月次メールの上方修正一覧の簡略化（急がない）
**方針：** 配当スコア100位以内は詳細を表示し、それより下位は件数のみに簡略化する。
