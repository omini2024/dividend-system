#!/usr/bin/env python3
"""
fetch_prices.py
AllCandidates（annual_result.xlsx）の全銘柄について、日足OHLC（配当・分割調整済み）を
yfinanceで2005年から取得し、validation/prices/<ティッカー>.csv に保存する。

  cd ~/dividend-system && .venv/bin/python validation/fetch_prices.py

- 既に保存済みの銘柄はスキップ（途中で止まっても再実行で続きから）
- 取得失敗は validation/prices/_failed.txt に記録
"""
import time
from pathlib import Path

import pandas as pd
import yfinance as yf

BASE = Path(__file__).resolve().parent
ROOT = BASE.parent
OUT = BASE / "prices"
START = "2005-01-01"
CHUNK = 50


def main():
    OUT.mkdir(exist_ok=True)
    tickers = (pd.read_excel(ROOT / "output" / "annual_result.xlsx", sheet_name="AllCandidates")
               ["ティッカー"].dropna().astype(str).unique().tolist())
    todo = [t for t in tickers if not (OUT / f"{t}.csv").exists()]
    print(f"対象 {len(tickers)} 銘柄 / 未取得 {len(todo)} 銘柄")
    failed = []
    for i in range(0, len(todo), CHUNK):
        chunk = todo[i:i + CHUNK]
        for attempt in range(3):
            try:
                raw = yf.download(chunk, start=START, auto_adjust=True, group_by="ticker",
                                  progress=False, threads=True)
                break
            except Exception as e:
                print(f"  再試行 {attempt + 1}: {e}")
                time.sleep(10)
        else:
            failed += chunk
            continue
        for t in chunk:
            try:
                df = raw[t][["Open", "High", "Low", "Close"]].dropna()
                df = df[(df["Close"] > 0) & (df["Open"] > 0)]
                if len(df) < 300:
                    raise ValueError("データ不足")
                df.index.name = "Date"
                df.to_csv(OUT / f"{t}.csv", float_format="%.4f")
            except Exception:
                failed.append(t)
        print(f"  {min(i + CHUNK, len(todo))}/{len(todo)} 完了", flush=True)
        time.sleep(2)
    (OUT / "_failed.txt").write_text("\n".join(failed), encoding="utf-8")
    print(f"保存 {len(list(OUT.glob('*.csv')))} 銘柄 / 失敗 {len(failed)} 銘柄")


if __name__ == "__main__":
    main()
