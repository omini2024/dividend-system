# ==============================
# 【案A-1】月次監視用：株価連動指標の現在株価による再計算
#
# 対象4指標（定義は annual_select.py 改良2/改良8 に準拠）
#   利回り%(3年平均) = 平均配当(3年) / 株価 × 100   （平均配当なしは確定配当(前年)）
#   PBR              = 選定時PBR × 株価比   ※BPS一定と仮定
#   理論利回り%      = DOE / PBR
#   実質PBR倍率      = DOE / 利回り
# 財務5指標（配当性向/ROE/DOE/売上成長率/負債比率）は決算時のみ変化するため据え置き。
#
# 株価比 = 最新終値 / 選定日以前の直近終値（同一の分割調整済み系列から算出）
#   auto_adjust=False の Close は分割調整済み・配当未調整 → 選定後の株式分割に影響されない
#
# 取得失敗時の扱い
#   背景(AllCandidates)：取得失敗・株価比範囲外は背景から除外（上場廃止等は現母集団に含めない）
#   Final7           ：業種中央値→全体中央値で補完して計算するが、当月 flag は 0（判定不能）
#   株価比が [RATIO_MIN, RATIO_MAX] 外 → データ破損等とみなし取得失敗と同じ扱い
#   背景の取得成功率 < SUCCESS_ABORT → 当月の月次スコアリング自体を中止（status="abort"）
# ==============================
import logging
import time

import numpy as np
import pandas as pd
import yfinance as yf

# 上場廃止銘柄等の大量エラー出力を抑制（失敗銘柄はレポートにまとめて出す）
logging.getLogger("yfinance").setLevel(logging.CRITICAL)

PRICE_LINKED_COLS = ["利回り%(3年平均)", "PBR", "理論利回り%", "実質PBR倍率"]

CHUNK_SIZE    = 200     # yf.download 1回あたりの銘柄数
RETRY_SLEEP   = 3.0     # 失敗分リトライ前の待機秒
LOOKBACK_DAYS = 10      # 選定日前の取得余裕（休場日対策）
RATIO_MIN     = 0.4     # 選定時比 -60% 未満は異常値扱い
RATIO_MAX     = 2.5     # 選定時比 +150% 超は異常値扱い
SUCCESS_WARN  = 0.90    # 背景の取得成功率がこれ未満ならメールで警告
SUCCESS_ABORT = 0.50    # これ未満なら月次スコアリング中止


def _pair_from_series(s, sel_ts):
    """終値系列から (選定日以前の直近終値, 最新終値) を返す。取れなければ None。"""
    s = s.dropna()
    if s.empty:
        return None
    if getattr(s.index, "tz", None) is not None:
        s.index = s.index.tz_localize(None)
    base = s.loc[:sel_ts]
    if base.empty:
        return None
    return float(base.iloc[-1]), float(s.iloc[-1])


def _download_chunk(batch, sel_ts):
    """batch の {ticker: (基準終値, 最新終値)} を返す。例外時は空dict。"""
    out = {}
    try:
        df = yf.download(
            batch, start=(sel_ts - pd.Timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%d"),
            interval="1d", group_by="ticker",
            auto_adjust=False, actions=False, threads=True, progress=False,
        )
    except Exception as e:
        print(f"   ⚠️ yf.download 例外: {e}")
        return out
    if df is None or df.empty:
        return out

    if isinstance(df.columns, pd.MultiIndex):
        level0 = set(df.columns.get_level_values(0))
        for t in batch:
            if t not in level0:
                continue
            try:
                pair = _pair_from_series(df[t]["Close"], sel_ts)
            except KeyError:
                continue
            if pair:
                out[t] = pair
    elif len(batch) == 1 and "Close" in df.columns:
        pair = _pair_from_series(df["Close"], sel_ts)
        if pair:
            out[batch[0]] = pair
    return out


def fetch_price_pairs(tickers, selected_date, chunk_size=CHUNK_SIZE):
    """チャンク分割で一括取得し、失敗分を1回だけリトライ。(pairs, failed) を返す。"""
    sel_ts = pd.Timestamp(selected_date)
    tickers = list(dict.fromkeys(tickers))
    closes = {}
    for i in range(0, len(tickers), chunk_size):
        closes.update(_download_chunk(tickers[i:i + chunk_size], sel_ts))

    failed = [t for t in tickers if t not in closes]
    if failed:
        time.sleep(RETRY_SLEEP)
        for i in range(0, len(failed), chunk_size):
            closes.update(_download_chunk(failed[i:i + chunk_size], sel_ts))
        failed = [t for t in tickers if t not in closes]
    return closes, failed


def _recalc_row(row, ratio):
    """1行分の株価連動4指標を株価比 ratio で再計算した dict を返す。"""
    sel_price = float(row.get("株価", 0) or 0)
    new_price = sel_price * ratio
    doe       = float(row.get("DOE%", 0) or 0)
    avg_div   = float(row.get("平均配当(3年)", 0) or 0) or float(row.get("確定配当(前年)", 0) or 0)
    y0        = float(row.get("利回り%(3年平均)", 0) or 0)
    pbr0      = float(row.get("PBR", 0) or 0)

    # 選定時に 0（取得失敗・異常値で0埋め）だった指標は 0 のまま維持
    y_new   = (avg_div / new_price * 100) if (y0 > 0 and avg_div > 0 and new_price > 0) else y0
    pbr_new = pbr0 * ratio if pbr0 > 0 else 0.0
    th_new  = (doe / pbr_new) if (doe > 0 and pbr_new > 0) else 0.0
    rp_new  = (doe / y_new)   if (doe > 0 and y_new > 0)   else 0.0
    return {
        "利回り%(3年平均)": round(y_new, 2),
        "PBR":              round(pbr_new, 2),
        "理論利回り%":      round(th_new, 2),
        "実質PBR倍率":      round(rp_new, 2),
    }


def refresh_features(bg_df, f7_df, selected_date, sector_col="業種"):
    """
    bg_df : AllCandidates（列: ティッカー, 業種, 株価, 平均配当(3年), 確定配当(前年), DOE%, 4指標）
    f7_df : Final7 details（同上）
    selected_date : final7.json の selected_date（株価比の基準日）
    戻り値: (bg_new, f7_new, report)  ※bg_new は取得失敗・範囲外を除外済み
    """
    bg_df = bg_df.copy().reset_index(drop=True)
    f7_df = f7_df.copy().reset_index(drop=True)
    all_tickers = list(f7_df["ティッカー"]) + list(bg_df["ティッカー"])

    t0 = time.time()
    pairs, failed = fetch_price_pairs(all_tickers, selected_date)
    elapsed = time.time() - t0

    def _ratios(df):
        r = df["ティッカー"].map(lambda t: pairs[t][1] / pairs[t][0]
                                 if t in pairs and pairs[t][0] > 0 else np.nan)
        got = r.notna()
        in_range = got & (r >= RATIO_MIN) & (r <= RATIO_MAX)
        return r, got, in_range

    bg_r, bg_got, bg_ok = _ratios(bg_df)
    f7_r, f7_got, f7_ok = _ratios(f7_df)

    n_bg = len(bg_df)
    bg_success = float(bg_ok.mean()) if n_bg else 0.0
    out_of_range = {t: round(float(r), 3)
                    for t, r in zip(bg_df.loc[bg_got & ~bg_ok, "ティッカー"], bg_r[bg_got & ~bg_ok])}

    # 補完用中央値（背景の有効値から算出。Final7 の失敗時のみ使用）
    bg_valid_r = bg_r.where(bg_ok)
    global_med = float(bg_valid_r.median()) if bg_ok.any() else 1.0
    sector_med = (
        pd.DataFrame({"s": bg_df[sector_col], "r": bg_valid_r}).dropna()
        .groupby("s")["r"].median().to_dict()
        if sector_col in bg_df.columns else {}
    )
    f7_r_f = f7_r.where(f7_ok)
    miss = f7_r_f.isna()
    if sector_col in f7_df.columns:
        f7_r_f[miss] = f7_df.loc[miss, sector_col].map(sector_med)
    f7_r_f = f7_r_f.fillna(global_med)

    # 背景は有効分のみ残す
    bg_df = bg_df[bg_ok].reset_index(drop=True)
    bg_r_ok = bg_r[bg_ok].reset_index(drop=True)

    for df, ratio in ((bg_df, bg_r_ok), (f7_df, f7_r_f)):
        new_vals = [_recalc_row(row, r) for (_, row), r in zip(df.iterrows(), ratio)]
        for col in PRICE_LINKED_COLS:
            df[col] = [v[col] for v in new_vals]

    if bg_success < SUCCESS_ABORT:
        status = "abort"
    elif bg_success < SUCCESS_WARN:
        status = "warn"
    else:
        status = "ok"

    report = {
        "status":          status,
        "elapsed_sec":     round(elapsed, 1),
        "n_bg":            n_bg,
        "n_bg_used":       len(bg_df),
        "bg_success_rate": round(bg_success, 3),
        "failed":          failed,
        "out_of_range":    out_of_range,
        "f7_unreliable":   list(f7_df.loc[~f7_ok, "ティッカー"]),
        "global_median_ratio": round(global_med, 4),
        "bg_ratio":        bg_r_ok,           # 有効株価比（計測・分析用）
    }
    return bg_df, f7_df, report


def format_report(rep):
    """メール・ログ用の1〜2行サマリー。"""
    line = (
        f"■ 株価更新: 背景{rep['n_bg']}社中{rep['n_bg_used']}社使用 "
        f"(取得失敗{len(rep['failed'])}/範囲外{len(rep['out_of_range'])}を除外) "
        f"/ 所要{rep['elapsed_sec']:.1f}秒 / 市場中央値 株価比{rep['global_median_ratio']:.3f}"
    )
    if rep["status"] == "warn":
        line += "\n  ⚠️ 取得成功率が低下しています（背景の除外銘柄が多い）"
    elif rep["status"] == "abort":
        line += "\n  🛑 取得成功率不足のため当月の月次異常スコアリングを中止しました"
    if rep["f7_unreliable"]:
        line += f"\n  ⚠️ Final7株価取得不可/異常値（当月判定不能）: {', '.join(rep['f7_unreliable'])}"
    return line
