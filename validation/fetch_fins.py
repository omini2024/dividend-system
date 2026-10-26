#!/usr/bin/env python3
"""
fetch_fins.py
J-Quants /fins/summary（決算短信サマリー・業績予想修正）を、価格取得済みの銘柄
（validation/prices/*.csv）について銘柄ごとに取得し、validation/fins/<ティッカー>.csv に保存する。

  cd ~/dividend-system && .venv/bin/python validation/fetch_fins.py
  Standardプラン(10年分)の場合:  ... fetch_fins.py --out fins10 --interval 0.55

- APIキーは環境変数 JQUANTS_API_KEY、なければ annual_select.py の JQUANTS_API_KEY を読む
- Lightプランは過去5年分。取得済み銘柄はスキップ（再実行で続きから）
- レート制限（Light: 60回/分）に合わせて1.1秒間隔
"""
import argparse
import os
import re
import sys
import time
from pathlib import Path

import jquantsapi
import pandas as pd

BASE = Path(__file__).resolve().parent
ROOT = BASE.parent
PRICES = BASE / "prices"


def api_key():
    k = os.environ.get("JQUANTS_API_KEY")
    if k:
        return k
    m = re.search(r'JQUANTS_API_KEY\s*=\s*["\']([^"\']+)["\']',
                  (ROOT / "annual_select.py").read_text(encoding="utf-8"))
    if not m:
        sys.exit("APIキーが見つかりません（環境変数 JQUANTS_API_KEY を設定してください）")
    return m.group(1)


def to_jq(ticker):
    """'8057.T' -> '80570'（J-Quantsの5桁コード）"""
    c = ticker.split(".")[0]
    return c if len(c) == 5 else c + "0"     # 優先株など5桁コードはそのまま


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="fins", help="保存先（validation/ 配下）")
    ap.add_argument("--interval", type=float, default=1.1, help="呼び出し間隔秒（Light 1.1 / Standard 0.55）")
    a = ap.parse_args()
    OUT, INTERVAL = BASE / a.out, a.interval
    OUT.mkdir(exist_ok=True)
    client = jquantsapi.ClientV2(api_key=api_key())
    tickers = sorted(p.stem for p in PRICES.glob("*.csv"))
    todo = [t for t in tickers if not (OUT / f"{t}.csv").exists()]
    print(f"対象 {len(tickers)} 銘柄 / 未取得 {len(todo)} 銘柄（約 {len(todo) * INTERVAL / 60:.0f} 分）")
    failed, streak = [], 0
    for i, t in enumerate(todo, 1):
        for attempt in range(4):
            try:
                df, _ = client.get_fin_summary_cursor(code=to_jq(t))
                df.to_csv(OUT / f"{t}.csv", index=False)   # 0件でも空ファイルを残し再取得を防ぐ
                streak = 0
                break
            except Exception as e:
                err = f"{type(e).__name__}: {str(e)[:200]}"
                if attempt == 0 and len(failed) < 3:
                    print(f"  エラー {t}: {err}", flush=True)
                time.sleep(30 * (attempt + 1))         # 30, 60, 90秒待って再試行
        else:
            failed.append(f"{t}\t{err}")
            streak += 1
            if streak >= 5:
                print("  5銘柄連続で失敗したため中断します（上のエラー内容を確認してください）")
                break
        if i % 50 == 0:
            print(f"  {i}/{len(todo)} 完了", flush=True)
        time.sleep(INTERVAL)
    (OUT / "_failed.txt").write_text("\n".join(failed), encoding="utf-8")
    print(f"保存 {len(list(OUT.glob('*.csv')))} 銘柄 / 失敗 {len(failed)} 銘柄")


if __name__ == "__main__":
    main()
