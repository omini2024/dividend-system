#!/usr/bin/env python3
"""
event_study.py
業績予想の修正・決算ガイダンスを使った買いタイミングの検証（イベントスタディ）

方針（事前固定・最適化なし）:
  ルールと保有期間を先に決めてから一度だけ検証する。パラメータ探索をしないので
  全期間が「未使用データ」として扱える（データが5年しかない Light プラン向け）。

イベント定義（会社予想の営業利益。営業利益がない銘柄は経常利益で代替）:
  E1 上方修正   : 同じ決算期の会社予想が、前回開示の予想から +10% 以上引き上げ  ← 主仮説
  E3 強気予想   : 本決算時の来期予想が、当期実績から +10% 以上の増益            ← 主仮説
  E2 下方修正   : 同じく -10% 以上の引き下げ                                   ← 対照（マイナスになるはず）

売買:
  開示日の「翌営業日の始値」で買い、HOLD 営業日後の終値で売る（既定60日≒3ヶ月）
  ※ 開示が場中でも翌日始値にすることで、先読みを確実に排除する

比較対象（ランダム）:
  各イベントと「同じ買い日」に、銘柄群から無作為に1銘柄を買ったとした場合。
  これを N 回繰り返し、イベントの平均リターン以上になった割合を p値とする。
  同じ日に買うので、相場全体の上げ下げの影響は相殺される。

使い方:
  .venv/bin/python validation/event_study.py
  オプション: --hold 60 --n-random 2000 --cost 0.003 --th 0.10
"""
import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

BASE = Path(__file__).resolve().parent


# ============================================================
# 読み込み
# ============================================================
def load_prices(d):
    px = {}
    for f in sorted(Path(d).glob("*.csv")):
        df = pd.read_csv(f, parse_dates=["Date"]).set_index("Date").sort_index()
        df = df[["Open", "Close"]].dropna()
        if len(df) > 300:
            px[f.stem] = df
    return px


NUM = ["OP", "OdP", "FOP", "FOdP", "NxFOP", "NxFOdP"]


def load_fins(d):
    rows = []
    for f in sorted(Path(d).glob("*.csv")):
        if f.stat().st_size == 0:
            continue
        try:
            df = pd.read_csv(f, dtype=str)
        except pd.errors.EmptyDataError:
            continue
        if df.empty or "DiscDate" not in df.columns:
            continue
        df["ticker"] = f.stem
        rows.append(df)
    if not rows:
        return pd.DataFrame()
    fin = pd.concat(rows, ignore_index=True)
    for c in NUM:
        fin[c] = pd.to_numeric(fin.get(c), errors="coerce")
    for c in ["DiscDate", "CurFYEn", "NxtFYEn"]:
        fin[c] = pd.to_datetime(fin.get(c), errors="coerce")
    for c in ["DiscTime", "DocType", "CurPerType"]:
        fin[c] = fin[c].fillna("") if c in fin.columns else ""
    return fin.sort_values(["ticker", "DiscDate", "DiscTime"]).reset_index(drop=True)


# ============================================================
# イベント抽出（開示時点で入手可能な情報のみ使用）
# ============================================================
def extract_events(fin, th):
    ev = []
    for tk, g in fin.groupby("ticker", sort=False):
        # どの利益指標を使うか銘柄ごとに固定（営業利益が一度でもあれば営業利益）
        use_op = g["FOP"].notna().any() or g["NxFOP"].notna().any()
        f_cur, f_nx, act = ("FOP", "NxFOP", "OP") if use_op else ("FOdP", "NxFOdP", "OdP")
        last = {}   # 決算期末日 -> 直近の会社予想
        for r in g.itertuples(index=False):
            d = r.DiscDate
            if pd.isna(d):
                continue
            ptype = str(getattr(r, "CurPerType", ""))
            doc = str(getattr(r, "DocType", ""))
            # 本決算の短信か（予想修正の開示も CurPerType=FY になるため DocType で判別）
            if doc and doc != "nan":
                is_fy_result = doc.startswith("FYFinancialStatements")
            else:
                is_fy_result = ptype == "FY" and pd.notna(getattr(r, act))
            # (1) 当期予想の修正（四半期決算・業績予想修正の開示）
            fy, fc = r.CurFYEn, getattr(r, f_cur)
            if pd.notna(fy) and pd.notna(fc) and not is_fy_result:
                prev = last.get(fy)
                if prev is not None and prev > 0:
                    rev = fc / prev - 1
                    if rev >= th:
                        ev.append((tk, d, "E1_上方修正", rev))
                    elif rev <= -th:
                        ev.append((tk, d, "E2_下方修正", rev))
                last[fy] = fc
            # (2) 本決算: 来期予想 vs 当期実績
            if is_fy_result:
                nfy, nfc, a = r.NxtFYEn, getattr(r, f_nx), getattr(r, act)
                if pd.notna(nfc) and pd.notna(a) and a > 0:
                    g_ = nfc / a - 1
                    if g_ >= th:
                        ev.append((tk, d, "E3_強気予想", g_))
                if pd.notna(nfy) and pd.notna(nfc):
                    last[nfy] = nfc
    out = pd.DataFrame(ev, columns=["ticker", "disc_date", "event", "size"])
    # 同一銘柄・同日の重複は1件に
    return out.drop_duplicates(["ticker", "disc_date", "event"]).reset_index(drop=True)


# ============================================================
# リターン計算
# ============================================================
class Px:
    def __init__(self, px):
        self.t = {k: (v.index.values.astype("datetime64[ns]"), v["Open"].values, v["Close"].values)
                  for k, v in px.items()}

    def ret(self, tk, disc_date, hold, cost):
        idx, o, c = self.t[tk]
        i0 = np.searchsorted(idx, np.datetime64(disc_date, "ns"), side="right")   # 翌営業日
        i1 = i0 + hold
        if i1 >= len(idx):
            return None, None
        return idx[i0], c[i1] / o[i0] * (1 - cost) - 1


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--prices", default=str(BASE / "prices"))
    ap.add_argument("--fins", default=str(BASE / "fins"))
    ap.add_argument("--out", default=str(BASE / "results_event"))
    ap.add_argument("--hold", type=int, default=60, help="保有営業日数（主判定）")
    ap.add_argument("--th", type=float, default=0.10, help="修正率・増益率の閾値")
    ap.add_argument("--cost", type=float, default=0.003)
    ap.add_argument("--n-random", type=int, default=2000)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--start", help="判定に使うイベントの開示日の開始 (YYYY-MM-DD)")
    ap.add_argument("--end", help="同 終了（この日を含まない）")
    a = ap.parse_args()

    px = load_prices(a.prices)
    fin = load_fins(a.fins)
    if fin.empty:
        raise SystemExit("財務データがありません。先に fetch_fins.py を実行してください。")
    fin = fin[fin["ticker"].isin(px)]
    print(f"価格 {len(px)} 銘柄 / 財務 {fin['ticker'].nunique()} 銘柄・{len(fin)} 開示 "
          f"（{fin['DiscDate'].min().date()}〜{fin['DiscDate'].max().date()}）")

    events = extract_events(fin, a.th)          # 抽出は全期間（直前の予想を参照するため）
    if a.start:
        events = events[events["disc_date"] >= pd.Timestamp(a.start)]
    if a.end:
        events = events[events["disc_date"] < pd.Timestamp(a.end)]
    print(f"判定対象イベント {len(events)} 件（{events['disc_date'].min().date()}〜{events['disc_date'].max().date()}）")
    P = Px(px)
    rng = np.random.default_rng(a.seed)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)

    # 各買い日にランダム候補となる銘柄（その日に価格があり、保有期間を満了できるもの）
    tickers = list(px)

    results, detail = [], []
    horizons = sorted({20, a.hold, 120})
    for h in horizons:
        rec = []
        for e in events.itertuples(index=False):
            d0, r = P.ret(e.ticker, e.disc_date, h, a.cost)
            if r is not None:
                rec.append((e.ticker, e.disc_date, e.event, e.size, pd.Timestamp(d0), r))
        df = pd.DataFrame(rec, columns=["ticker", "disc_date", "event", "size", "entry", "ret"])
        if df.empty:
            continue
        # 買い日ごとのランダム候補リターンを一度だけ計算
        cand = {}
        for d0 in df["entry"].unique():
            rs = []
            for tk in tickers:
                _, r = P.ret(tk, pd.Timestamp(d0) - pd.Timedelta(days=1), h, a.cost)
                idx = P.t[tk][0]
                j = np.searchsorted(idx, np.datetime64(d0, "ns"))
                if r is not None and j < len(idx) and idx[j] == np.datetime64(d0, "ns"):
                    rs.append(r)
            cand[d0] = np.array(rs)
        df["mkt"] = df["entry"].map(lambda d: cand[d].mean() if len(cand[d]) else np.nan)
        df["excess"] = df["ret"] - df["mkt"]
        if h == a.hold:
            detail.append(df)
        for ev_name, g in df.groupby("event"):
            g = g.dropna(subset=["mkt"])
            sums = np.zeros(a.n_random)
            for d0, k in g["entry"].value_counts().items():
                c = cand[d0]
                sums += c[rng.integers(0, len(c), (a.n_random, k))].sum(axis=1)
            rand = sums / len(g)
            m = g["ret"].mean()
            p_hi = (np.sum(rand >= m) + 1) / (a.n_random + 1)
            p_lo = (np.sum(rand <= m) + 1) / (a.n_random + 1)
            yrs = g["entry"].dt.year
            by_year = g.groupby(yrs)["excess"].mean().mul(100).round(2).to_dict()
            results.append({
                "event": ev_name, "hold_days": h, "n": int(len(g)),
                "mean_ret_pct": round(100 * m, 2),
                "random_mean_pct": round(100 * rand.mean(), 2),
                "excess_pct": round(100 * (m - rand.mean()), 2),
                "win_vs_mkt_pct": round(100 * (g["excess"] > 0).mean(), 1),
                "p_upper": round(float(p_hi), 4), "p_lower": round(float(p_lo), 4),
                "excess_by_year_pct": {int(k): v for k, v in by_year.items()},
                "primary": h == a.hold,
            })

    if detail:
        pd.concat(detail).to_csv(out / f"events_hold{a.hold}.csv", index=False)
    (out / "summary.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n===== イベントスタディ結果（主判定 = 保有{a.hold}営業日, 閾値 ±{a.th:.0%}）=====")
    print(f"{'イベント':<10}{'保有日':>5}{'件数':>7}{'平均%':>8}{'乱数%':>8}{'超過%':>8}{'対市場勝率%':>11}{'p値':>8}")
    for r in sorted(results, key=lambda x: (x["event"], x["hold_days"])):
        p = r["p_lower"] if r["event"].startswith("E2") else r["p_upper"]
        mark = " ◀主" if r["primary"] else ""
        print(f"{r['event']:<10}{r['hold_days']:>5}{r['n']:>7}{r['mean_ret_pct']:>8}{r['random_mean_pct']:>8}"
              f"{r['excess_pct']:>8}{r['win_vs_mkt_pct']:>11}{p:>8}{mark}")
    print("\n判定基準: 主判定（◀主）の E1・E3 で p値 < 0.025（2仮説で補正）なら有意。")
    print("          E2（下方修正）は対照。マイナス方向に有意なら手法が正しく機能している証拠。")
    print("          年別の超過リターン（summary.json）が特定の年だけに偏っていないかも確認。")
    print(f"出力: {out}")


if __name__ == "__main__":
    main()
