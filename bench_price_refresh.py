# ==============================
# 案A-1 所要時間・取得成功率の計測（副作用なし）
#   monitor_log.xlsx / final7.json の更新、メール送信は一切行わない
#   実行: dividend-system ディレクトリで  python3 bench_price_refresh.py
# ==============================
import json
import os
import sys
import time

import pandas as pd

from price_refresh import PRICE_LINKED_COLS, format_report, refresh_features

OUTPUT_DIR = "output"
ANNUAL_RESULT_FILE = os.path.join(OUTPUT_DIR, "annual_result.xlsx")
FINAL7_JSON = os.path.join(OUTPUT_DIR, "final7.json")

t_all = time.time()
bg = pd.read_excel(ANNUAL_RESULT_FILE, sheet_name="AllCandidates")
with open(FINAL7_JSON, encoding="utf-8") as f:
    f7_json = json.load(f)
f7 = pd.DataFrame(f7_json["details"])
selected_date = f7_json["selected_date"]

need = ["ティッカー", "業種", "株価", "平均配当(3年)", "確定配当(前年)", "DOE%"] + PRICE_LINKED_COLS
missing = [c for c in need if c not in bg.columns]
if missing:
    sys.exit(f"❌ AllCandidates に必要列がありません: {missing}")

print(f"背景 {len(bg)} 社 + Final7 {len(f7)} 社 の株価を取得します（基準日 {selected_date}）...")
bg_new, f7_new, rep = refresh_features(bg, f7, selected_date)
print(format_report(rep))
print(f"総所要時間（Excel読込含む）: {time.time() - t_all:.1f} 秒")

if rep["failed"]:
    print(f"\n取得失敗 {len(rep['failed'])} 社: {rep['failed']}")
if rep["out_of_range"]:
    print(f"株価比 範囲外 {len(rep['out_of_range'])} 社: {rep['out_of_range']}")

# 株価比の分布（市場全体の動き・外れ値の確認）
r = rep["bg_ratio"]
print("\n背景 株価比（最新/基準日、使用分）分布:")
print(r.describe(percentiles=[.05, .25, .5, .75, .95]).round(3).to_string())

# Final7 再計算前後
print("\nFinal7 株価連動4指標（選定時 → 現在）:")
for (_, a), (_, b) in zip(f7.iterrows(), f7_new.iterrows()):
    vals = "  ".join(f"{c}:{a[c]}→{b[c]}" for c in PRICE_LINKED_COLS)
    print(f"  {a['ティッカー']}  {vals}")
