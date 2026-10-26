#!/usr/bin/env python3
"""
strategy_validator.py
売買ルールの統計的検証ツール（ウォークフォワード + ランダム売買比較）

目的:
  「そのルールは偶然より本当に優れているか」を、先読みなしで判定する。

検証の流れ:
  1. 各戦略の買いシグナルを月末時点で計算する（その時点までのデータのみ使用）
  2. 翌営業日の始値で買い、利確・損切り・時間切れのいずれかで売る（日足で判定）
  3. ウォークフォワード: 過去 TRAIN 年で最良のパラメータを選び、
     直後の TEST 年（未使用期間）にだけ適用して成績を記録。これを1年ずつずらす
  4. 未使用期間の成績を、同じ件数・同じ売却ルールのランダム売買 N 回と比較し、
     p値（ランダムが戦略以上になった割合）を出す

同梱の戦略:
  range_low  : 過去5年レンジの下位 th 以内 かつ 直近1ヶ月が上昇（底からの反転）
  momentum   : 12-1ヶ月モメンタム（直近1ヶ月を除く過去11ヶ月の騰落率）≥ th
  fft_cycle  : Gemini案の再現。過去120ヶ月の最強FFT周期の位相が「谷から上向き」

使い方:
  python3 strategy_validator.py --demo                      # 乱数データで動作確認
  python3 strategy_validator.py --tickers tickers.txt       # yfinanceで取得（例: 7203.T を1行1銘柄）
  python3 strategy_validator.py --csv-dir ./prices          # CSV（Date,Open,High,Low,Close）を使用
  オプション: --strategies range_low momentum --n-random 1000 --cost 0.003 --out results

注意:
  - 現在上場している銘柄だけで検証すると、上場廃止銘柄が抜けて成績が良く出る（生存者バイアス）
  - p値 < 0.05 でも複数戦略を試せばどれかは偶然通る。戦略数で割って解釈する（例: 3戦略なら < 0.017）
"""
import argparse
import itertools
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

TD_PER_MONTH = 21

# ============================================================
# 設定（ここを編集してパラメータ候補を変更）
# ============================================================
EXIT_GRID = {
    "tp": [0.15, 0.30, 0.50],   # 利確率
    "sl": [0.10, 0.20],         # 損切り率
    "tmax": [3, 6, 12],         # 最大保有月数（時間切れ）
}
TRAIN_YEARS = 5
TEST_YEARS = 1
MIN_TRAIN_TRADES = 30


# ============================================================
# データ読み込み
# ============================================================
def load_csv_dir(path):
    data = {}
    for f in sorted(Path(path).glob("*.csv")):
        df = pd.read_csv(f, parse_dates=["Date"]).set_index("Date").sort_index()
        df = df[["Open", "High", "Low", "Close"]].dropna()
        if len(df) > 300:
            data[f.stem] = df
    return data


def load_yfinance(tickers, start):
    import yfinance as yf
    raw = yf.download(tickers, start=start, auto_adjust=True,
                      group_by="ticker", progress=False, threads=True)
    data = {}
    for t in tickers:
        try:
            df = raw[t] if len(tickers) > 1 else raw
            df = df[["Open", "High", "Low", "Close"]].dropna()
            df = df[df["Close"] > 0]
            if len(df) > 300:
                data[t] = df
        except KeyError:
            print(f"  取得失敗: {t}", file=sys.stderr)
    return data


def make_demo(n_tickers=80, years=20, seed=1):
    """周期性もエッジも一切ない乱数株価。どの戦略も有意にならないのが正常。"""
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2005-01-03", periods=years * 252)
    data = {}
    for i in range(n_tickers):
        vol = rng.uniform(0.015, 0.035)
        r = rng.normal(0.0002, vol, len(idx))
        close = 1000 * np.exp(np.cumsum(r))
        openp = close * np.exp(rng.normal(0, vol * 0.3, len(idx)))
        high = np.maximum(openp, close) * np.exp(np.abs(rng.normal(0, vol * 0.5, len(idx))))
        low = np.minimum(openp, close) * np.exp(-np.abs(rng.normal(0, vol * 0.5, len(idx))))
        data[f"DEMO{i:03d}"] = pd.DataFrame(
            {"Open": openp, "High": high, "Low": low, "Close": close}, index=idx)
    return data


# ============================================================
# 戦略（すべて因果的: 時点 t の判定に t より後のデータを使わない）
# ============================================================
def month_ends(df):
    s = df.index.to_series()
    return pd.DatetimeIndex(s.groupby([s.index.year, s.index.month]).max().values)


def sig_range_low(df, me, p):
    c = df["Close"]
    lo = c.rolling(1260, min_periods=1000).min()
    hi = c.rolling(1260, min_periods=1000).max()
    pos = (c - lo) / (hi - lo)
    r1m = c.pct_change(TD_PER_MONTH)
    return ((pos <= p["th"]) & (r1m > 0)).reindex(me).fillna(False)


def sig_momentum(df, me, p):
    c = df["Close"]
    mom = c.shift(TD_PER_MONTH) / c.shift(12 * TD_PER_MONTH) - 1
    return (mom >= p["th"]).reindex(me).fillna(False)


def sig_fft_cycle(df, me, p):
    win = 120
    mc = np.log(df["Close"].reindex(me).values)
    out = np.zeros(len(me), dtype=bool)
    t = np.arange(win)
    for i in range(win - 1, len(mc)):
        x = mc[i - win + 1:i + 1]
        x = x - np.polyval(np.polyfit(t, x, 1), t)      # 最小二乗でトレンド除去
        F = np.fft.rfft(x)
        k = 2 + int(np.argmax(np.abs(F[2:])))           # 周期 < win/1.5 の範囲で最強成分
        A = 2 * np.abs(F[k]) / win
        w = 2 * np.pi * k / win
        ph = np.angle(F[k])
        val = A * np.cos(w * (win - 1) + ph)
        der = -A * w * np.sin(w * (win - 1) + ph)
        out[i] = (val < -p["th"] * A) and (der > 0)     # 谷付近で上向き
    return pd.Series(out, index=me)


STRATEGIES = {
    "range_low": (sig_range_low, {"th": [0.1, 0.2, 0.3]}),
    "momentum": (sig_momentum, {"th": [0.1, 0.2, 0.4]}),
    "fft_cycle": (sig_fft_cycle, {"th": [0.3, 0.5, 0.7]}),
}


def grid(d):
    keys = list(d)
    return [dict(zip(keys, v)) for v in itertools.product(*d.values())]


# ============================================================
# 売買シミュレーション
# ============================================================
class Book:
    """銘柄ごとの numpy 配列を保持し、1トレードを高速に計算する。"""

    def __init__(self, data):
        self.t = {}
        self.memo = {}
        for k, df in data.items():
            self.t[k] = (df.index.values.astype("datetime64[ns]"), df["Open"].values,
                         df["High"].values, df["Low"].values, df["Close"].values)

    def trade(self, tk, sig_date, ex, cost):
        """同一条件の取引結果はキャッシュして再利用（ウォークフォワードの重複計算を回避）。"""
        key = (tk, sig_date, ex["tp"], ex["sl"], ex["tmax"], cost)
        r = self.memo.get(key)
        if r is None and key not in self.memo:
            r = self._trade(tk, sig_date, ex, cost)
            self.memo[key] = r
        return r

    def _trade(self, tk, sig_date, ex, cost):
        """sig_date の翌営業日始値で買い、(exit_date, 総リターン, 理由) を返す。"""
        idx, o, h, l, c = self.t[tk]
        i0 = np.searchsorted(idx, np.datetime64(sig_date), side="right")
        if i0 >= len(idx):
            return None
        entry = o[i0]
        tp, sl = entry * (1 + ex["tp"]), entry * (1 - ex["sl"])
        i_end = min(i0 + ex["tmax"] * TD_PER_MONTH, len(idx) - 1)
        L, H, O = l[i0:i_end + 1], h[i0:i_end + 1], o[i0:i_end + 1]
        hit_sl = L <= sl
        hit_tp = H >= tp
        j_sl = np.argmax(hit_sl) if hit_sl.any() else 10**9
        j_tp = np.argmax(hit_tp) if hit_tp.any() else 10**9
        if j_sl <= j_tp and j_sl < 10**9:                 # 同日は保守的に損切り扱い
            j, px, why = j_sl, min(sl, O[j_sl]) if j_sl > 0 else sl, "SL"
        elif j_tp < 10**9:
            j, px, why = j_tp, max(tp, O[j_tp]) if j_tp > 0 else tp, "TP"
        else:
            j, px = i_end - i0, c[i_end]
            why = "TIME" if i0 + ex["tmax"] * TD_PER_MONTH <= len(idx) - 1 else "END"
        ret = px / entry * (1 - cost) - 1
        return idx[i0 + j], ret, why, idx[i0]


def run_trades(book, signals, ex, cost):
    """signals: [(ticker, sig_date)]。同一銘柄の保有中は新規買いしない。"""
    rows, busy = [], {}
    for tk, d in signals:
        if tk in busy and np.datetime64(d) < busy[tk]:
            continue
        r = book.trade(tk, d, ex, cost)
        if r is None:
            continue
        exit_d, ret, why, entry_d = r
        busy[tk] = exit_d
        rows.append((tk, pd.Timestamp(entry_d), pd.Timestamp(exit_d), ret, why))
    return pd.DataFrame(rows, columns=["ticker", "entry", "exit", "ret", "why"])


# ============================================================
# ウォークフォワード + ランダム比較
# ============================================================
def evaluate(name, data, book, cost, n_random, rng):
    func, sgrid = STRATEGIES[name]
    me_map = {tk: month_ends(df) for tk, df in data.items()}

    print(f"[{name}] シグナル計算中…", flush=True)
    sig_cache = {}
    for sp in grid(sgrid):
        sigs = []
        for tk, df in data.items():
            s = func(df, me_map[tk], sp)
            sigs += [(tk, d) for d in s.index[s.values]]
        sigs.sort(key=lambda x: (x[1], x[0]))
        sig_cache[json.dumps(sp)] = sigs

    all_me = sorted(set().union(*me_map.values()))
    first, last = pd.Timestamp(all_me[0]), pd.Timestamp(all_me[-1])
    ts = first + pd.DateOffset(years=TRAIN_YEARS)
    oos, windows = [], []
    while ts + pd.DateOffset(years=TEST_YEARS) <= last + pd.DateOffset(days=1):
        te = ts + pd.DateOffset(years=TEST_YEARS)
        tr0 = ts - pd.DateOffset(years=TRAIN_YEARS)
        best = None
        for sk, sigs in sig_cache.items():
            tr_sigs = [x for x in sigs if tr0 <= x[1] < ts]
            for ex in grid(EXIT_GRID):
                tdf = run_trades(book, tr_sigs, ex, cost)
                tdf = tdf[tdf["exit"] < ts]               # 学習期間内で完結した取引のみ
                if len(tdf) < MIN_TRAIN_TRADES:
                    continue
                score = tdf["ret"].mean()
                if best is None or score > best[0]:
                    best = (score, sk, ex)
        if best is not None:
            _, sk, ex = best
            te_sigs = [x for x in sig_cache[sk] if ts <= x[1] < te]
            tdf = run_trades(book, te_sigs, ex, cost)
            tdf["params"] = sk + " " + json.dumps(ex)
            oos.append(tdf)
            windows.append((ts, te, ex, len(tdf)))
            print(f"  {ts.date()}〜{te.date()}  採用 {sk} {ex}  検証取引 {len(tdf)}件", flush=True)
        ts = te

    if not oos or sum(len(x) for x in oos) == 0:
        print(f"[{name}] 検証期間に取引が発生しませんでした。")
        return None, None
    oos_df = pd.concat(oos, ignore_index=True)

    # ランダム売買: 各期間で同件数・同売却ルール・同じ月末判定日の候補から無作為抽出
    pool = {}
    for (ts, te, ex, k) in windows:
        cands = [(tk, d) for tk, mes in me_map.items() for d in mes
                 if ts <= d < te and np.searchsorted(book.t[tk][0], np.datetime64(d)) >= 252]
        pool[ts] = cands
    print(f"[{name}] ランダム売買 {n_random} 回…", flush=True)
    # 各期間の候補すべての結果を先に一度だけ計算し、抽選は配列の添字で行う（高速化）
    sums, cnts = np.zeros(n_random), np.zeros(n_random)
    for (ts, te, ex, k) in windows:
        if k == 0 or not pool[ts]:
            continue
        rets = np.array([r[1] for r in (book.trade(tk, d, ex, cost) for tk, d in pool[ts])
                         if r is not None])
        if len(rets) == 0:
            continue
        draws = rets[rng.integers(0, len(rets), (n_random, k))]
        sums += draws.sum(axis=1)
        cnts += k
    rand_means = np.where(cnts > 0, sums / np.maximum(cnts, 1), np.nan)
    book.memo.clear()

    m = oos_df["ret"].mean()
    p = (np.sum(rand_means >= m) + 1) / (np.sum(~np.isnan(rand_means)) + 1)
    hold_m = ((oos_df["exit"] - oos_df["entry"]).dt.days / 30.4).mean()
    summary = {
        "strategy": name,
        "oos_trades": int(len(oos_df)),
        "mean_ret_pct": round(100 * m, 2),
        "median_ret_pct": round(100 * oos_df["ret"].median(), 2),
        "win_rate_pct": round(100 * (oos_df["ret"] > 0).mean(), 1),
        "avg_hold_months": round(hold_m, 1),
        "exit_reasons": oos_df["why"].value_counts().to_dict(),
        "random_mean_pct": round(100 * np.nanmean(rand_means), 2),
        "random_p95_pct": round(100 * np.nanpercentile(rand_means, 95), 2),
        "p_value": round(float(p), 4),
    }
    return summary, (oos_df, rand_means)


def plot(name, oos_df, rand_means, out):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return
    m = oos_df["ret"].mean() * 100
    fig, ax = plt.subplots(figsize=(7, 4))
    ax.hist(rand_means * 100, bins=40, color="#9aa5b1")
    ax.axvline(m, color="#c0392b", lw=2, label=f"strategy {m:.2f}%")
    ax.set_xlabel("mean return per trade (%)  [random trades, out-of-sample]")
    ax.set_title(name)
    ax.legend()
    fig.tight_layout()
    fig.savefig(out / f"random_dist_{name}.png", dpi=110)
    plt.close(fig)


# ============================================================
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--demo", action="store_true", help="乱数データで動作確認")
    src.add_argument("--tickers", help="銘柄リスト（1行1銘柄, 例 7203.T）")
    src.add_argument("--csv-dir", help="銘柄別CSVのディレクトリ")
    ap.add_argument("--start", default="2005-01-01")
    ap.add_argument("--strategies", nargs="+", default=list(STRATEGIES), choices=list(STRATEGIES))
    ap.add_argument("--cost", type=float, default=0.003, help="往復コスト（手数料+スリッページ, 既定0.3%%）")
    ap.add_argument("--n-random", type=int, default=1000)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--out", default="validation_results")
    a = ap.parse_args()

    if a.demo:
        data = make_demo()
    elif a.tickers:
        tks = [l.strip() for l in open(a.tickers, encoding="utf-8") if l.strip() and not l.startswith("#")]
        data = load_yfinance(tks, a.start)
    else:
        data = load_csv_dir(a.csv_dir)
    if not data:
        sys.exit("価格データがありません。")
    print(f"銘柄数 {len(data)}  期間 {min(d.index[0] for d in data.values()).date()}〜"
          f"{max(d.index[-1] for d in data.values()).date()}")

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    book = Book(data)
    rng = np.random.default_rng(a.seed)
    results = []
    for name in a.strategies:
        summ, extra = evaluate(name, data, book, a.cost, a.n_random, rng)
        if summ is None:
            continue
        oos_df, rand_means = extra
        oos_df.to_csv(out / f"trades_oos_{name}.csv", index=False)
        plot(name, oos_df, rand_means, out)
        results.append(summ)

    if results:
        (out / "summary.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        bonf = 0.05 / len(results)
        print("\n===== 検証期間（未使用データ）の成績 =====")
        print(f"{'戦略':<11}{'件数':>6}{'平均%':>8}{'勝率%':>7}{'保有月':>7}{'乱数平均%':>10}{'乱数95%':>9}{'p値':>8}  判定")
        for r in results:
            ok = "有意" if r["p_value"] < bonf else "偶然と区別できず"
            print(f"{r['strategy']:<11}{r['oos_trades']:>6}{r['mean_ret_pct']:>8}{r['win_rate_pct']:>7}"
                  f"{r['avg_hold_months']:>7}{r['random_mean_pct']:>10}{r['random_p95_pct']:>9}{r['p_value']:>8}  {ok}")
        print(f"（有意水準 = 0.05 / 戦略数 {len(results)} = {bonf:.3f}）")
        print(f"出力: {out.resolve()}")


if __name__ == "__main__":
    main()
