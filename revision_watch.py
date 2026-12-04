#!/usr/bin/env python3
"""
revision_watch.py — 業績予想の上方修正ウォッチ（配当株候補 AllCandidates 対象）

検証結果（validation/event_study.py, 2016-2026）:
  会社予想営業利益の +10% 以上の上方修正後、翌営業日に買うと、同日の無作為買いに対し
  3ヶ月で平均 +0.7〜1.4% の超過リターン（2つの5年間でともに有意）。
  効果の多くは開示後 20 営業日以内に出るため、できるだけ早く知ることが重要。
  勝率は5割未満（平均は一部の大きな上昇に依存）→ 単独の売買判断ではなく、
  「候補銘柄を買う・買い増すタイミングの参考」として使う。

動作:
  1. 前回確認日〜今日の開示を J-Quants /fins/summary から日付指定で取得（1日1回の呼び出し）
  2. 銘柄ごとに「決算期別の直近会社予想」を状態ファイルに保持し、新しい予想と比較
  3. +10% 以上の上方修正（E1）と、Final7 保有銘柄の -10% 以上の下方修正を報告
     各行に AllCandidates 内の総合点順位（例: 順位 38/240）を表示

使い方:
  単独実行（毎営業日の実行を推奨）: .venv/bin/python revision_watch.py [--mail] [--days 7]
  monthly_monitor.py からは check_revisions() を呼んでレポート文字列を受け取る

ファイル:
  output/revision_state.json  直近予想の状態（初回は validation/fins10 または fins から自動構築）
  output/revision_log.csv     検出したイベントの履歴

変更履歴:
  2026-10-28 件名の件数を本文と一致（上方修正件数＋Final7下方修正件数）、候補順位の表示を追加
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "output"
STATE_FILE = OUTPUT / "revision_state.json"
LOG_FILE = OUTPUT / "revision_log.csv"
ANNUAL_RESULT = OUTPUT / "annual_result.xlsx"
FINAL7_JSON = OUTPUT / "final7.json"
SEED_DIRS = [ROOT / "validation" / "fins10", ROOT / "validation" / "fins"]

TH = 0.10            # 修正率の閾値（検証と同じ値。変更しないこと）
HOLD_NOTE = "目安: 開示翌営業日に買い、約3ヶ月（60営業日）"
API_INTERVAL = 1.1   # Light: 60回/分
SCORE_COL = "総合点"  # AllCandidates の順位付けに使う列


# ============================================================
# 共通
# ============================================================
def jq_to_ticker(code):
    code = str(code)
    return (code[:4] if len(code) == 5 and code.endswith("0") else code) + ".T"


def api_key():
    sys.path.insert(0, str(ROOT))
    from jquants_key import get_jquants_api_key
    return get_jquants_api_key()


def num(v):
    try:
        x = float(v)
        return None if x != x else x
    except (TypeError, ValueError):
        return None


def iso(v):
    try:
        t = pd.Timestamp(v)
        return None if pd.isna(t) else t.strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return None


def universe():
    """AllCandidates のティッカー集合と会社名、Final7 のティッカー集合"""
    names, final7 = {}, set()
    if ANNUAL_RESULT.exists():
        df = pd.read_excel(ANNUAL_RESULT, sheet_name="AllCandidates")
        names = dict(zip(df["ティッカー"].astype(str), df["会社名"].astype(str)))
    if FINAL7_JSON.exists():
        d = json.loads(FINAL7_JSON.read_text(encoding="utf-8"))
        for x in d.get("details", []):
            final7.add(x.get("ティッカー"))
        for x in d.get("tickers", []) if isinstance(d.get("tickers"), list) else []:
            final7.add(x)
    return names, final7


def candidate_ranks():
    """AllCandidates 内の総合点順位を {ティッカー: "順位/母数"} で返す（列がなければ空）。"""
    if not ANNUAL_RESULT.exists():
        return {}
    try:
        df = pd.read_excel(ANNUAL_RESULT, sheet_name="AllCandidates")
    except Exception as e:
        print(f"[revision_watch] 順位の取得に失敗: {type(e).__name__}: {str(e)[:120]}")
        return {}
    if SCORE_COL not in df.columns:
        print(f"[revision_watch] 列 '{SCORE_COL}' がないため順位表示を省略")
        return {}
    s = pd.to_numeric(df[SCORE_COL], errors="coerce")
    rk = s.rank(ascending=False, method="min")
    n = int(s.notna().sum())
    return {t: f"{int(r)}/{n}" for t, r in zip(df["ティッカー"].astype(str), rk) if r == r}


def rank_text(v):
    """ログ由来の NaN などを除き、表示用の順位文字列を返す。"""
    v = "" if v is None else str(v)
    return f" 順位 {v}" if v and v.lower() != "nan" else ""


# ============================================================
# 状態の更新（event_study.extract_events と同じ判定ロジック）
# ============================================================
def apply_row(state, tk, r):
    """1件の開示を状態に反映し、イベントがあれば (種類, 修正率, 新予想, 旧予想) を返す。"""
    s = state.setdefault(tk, {"metric": None, "fc": {}})
    if s["metric"] is None:
        if num(r.get("FOP")) is not None or num(r.get("NxFOP")) is not None:
            s["metric"] = "OP"
        elif num(r.get("FOdP")) is not None or num(r.get("NxFOdP")) is not None:
            s["metric"] = "OdP"
        else:
            return None
    f_cur, f_nx, act = ("FOP", "NxFOP", "OP") if s["metric"] == "OP" else ("FOdP", "NxFOdP", "OdP")
    doc = str(r.get("DocType") or "")
    ptype = str(r.get("CurPerType") or "")
    is_fy = doc.startswith("FYFinancialStatements") if doc and doc != "nan" \
        else (ptype == "FY" and num(r.get(act)) is not None)
    ev = None
    fy, fc = iso(r.get("CurFYEn")), num(r.get(f_cur))
    if fy and fc is not None and not is_fy:
        prev = s["fc"].get(fy)
        if prev is not None and prev > 0:
            rev = fc / prev - 1
            if rev >= TH:
                ev = ("上方修正", rev, fc, prev)
            elif rev <= -TH:
                ev = ("下方修正", rev, fc, prev)
        s["fc"][fy] = fc
    if is_fy:
        nfy, nfc = iso(r.get("NxtFYEn")), num(r.get(f_nx))
        if nfy and nfc is not None:
            s["fc"][nfy] = nfc
    # 古い決算期は捨てて状態を小さく保つ
    if len(s["fc"]) > 3:
        for k in sorted(s["fc"])[:-3]:
            s["fc"].pop(k)
    return ev


def sort_rows(df):
    return df.sort_values([c for c in ["DiscDate", "DiscTime", "Code"] if c in df.columns])


def build_seed_state(tickers):
    """検証用に取得済みの銘柄別CSVから初期状態を作る（API呼び出し不要）。"""
    src = next((d for d in SEED_DIRS if d.exists() and any(d.glob("*.csv"))), None)
    if src is None:
        return None
    state, last = {}, "2000-01-01"
    for f in sorted(src.glob("*.csv")):
        if f.stem not in tickers or f.stat().st_size == 0:
            continue
        try:
            df = pd.read_csv(f, dtype=str)
        except pd.errors.EmptyDataError:
            continue
        if df.empty:
            continue
        for r in sort_rows(df).to_dict("records"):
            apply_row(state, f.stem, r)
        last = max(last, str(df["DiscDate"].max())[:10])
    print(f"[revision_watch] 初期状態を {src.name}/ から構築: {len(state)} 銘柄（{last} まで）")
    return {"last_date": last, "tickers": state}


# ============================================================
# メイン処理
# ============================================================
def check_revisions(days=None, client=None, verbose=True):
    """前回確認日以降の開示を取得してイベントを検出し、(レポート文字列, イベントDataFrame) を返す。"""
    names, final7 = universe()
    tickers = set(names) | final7
    if not tickers:
        return "■ 業績予想の修正: 候補リスト(annual_result.xlsx)がないためスキップ", pd.DataFrame()
    ranks = candidate_ranks()

    st = json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else build_seed_state(tickers)
    if st is None:
        st = {"last_date": (date.today() - timedelta(days=days or 35)).isoformat(), "tickers": {}}
        print("[revision_watch] 初期データがないため、今回は状態の蓄積のみ（比較対象の旧予想がない銘柄は検出されません）")

    start = date.fromisoformat(st["last_date"])            # 前回最終日も再取得（夜間更新分の取りこぼし防止）
    if days:
        start = min(start, date.today() - timedelta(days=days))
    end = date.today()

    if client is None:
        import jquantsapi
        key = api_key()
        if not key:
            return "■ 業績予想の修正: J-Quants APIキーが見つからないためスキップ", pd.DataFrame()
        client = jquantsapi.ClientV2(api_key=key)

    frames, d = [], start
    while d <= end:
        if d.weekday() < 5:
            for attempt in range(3):
                try:
                    df, _ = client.get_fin_summary_cursor(date_yyyymmdd=d.strftime("%Y%m%d"))
                    if df is not None and not df.empty:
                        frames.append(df.astype(str))
                    break
                except Exception as e:
                    if attempt == 2:
                        print(f"[revision_watch] {d} 取得失敗: {type(e).__name__}: {str(e)[:120]}")
                    time.sleep(30 * (attempt + 1))
            time.sleep(API_INTERVAL)
        d += timedelta(days=1)

    events = []
    if frames:
        allrows = sort_rows(pd.concat(frames, ignore_index=True))
        for r in allrows.to_dict("records"):
            tk = jq_to_ticker(r.get("Code"))
            if tk not in tickers:
                continue
            ev = apply_row(st["tickers"], tk, r)
            if ev:
                kind, rev, new, old = ev
                events.append({
                    "検出日": date.today().isoformat(), "開示日": str(r.get("DiscDate"))[:10],
                    "ティッカー": tk, "会社名": names.get(tk, ""), "種類": kind,
                    "修正率%": round(100 * rev, 1), "新予想(百万円)": round(new / 1e6),
                    "旧予想(百万円)": round(old / 1e6), "Final7": tk in final7,
                    "決算期末": str(r.get("CurFYEn"))[:10],
                    "指標": "営業利益" if st["tickers"][tk]["metric"] == "OP" else "経常利益",
                    "候補順位": ranks.get(tk, ""),
                })
        st["last_date"] = max(st["last_date"], str(allrows["DiscDate"].max())[:10])

    OUTPUT.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    ev_df = pd.DataFrame(events)
    if not ev_df.empty:
        if LOG_FILE.exists():
            old = pd.read_csv(LOG_FILE, dtype=str)
            ev_df = ev_df[~(ev_df["ティッカー"] + ev_df["開示日"] + ev_df["種類"]).isin(
                old["ティッカー"] + old["開示日"] + old["種類"])]
            pd.concat([old, ev_df.astype(str)], ignore_index=True).to_csv(LOG_FILE, index=False)
        else:
            ev_df.to_csv(LOG_FILE, index=False)

    report = format_report(ev_df, start, end)
    if verbose:
        print(report)
    return report, ev_df


def format_report(ev_df, start, end):
    lines = [f"■ 業績予想の修正（{start}〜{end} の開示, AllCandidates 対象, 閾値 ±{TH:.0%}）"]
    up = ev_df[ev_df["種類"] == "上方修正"] if not ev_df.empty else ev_df
    dn = ev_df[(ev_df["種類"] == "下方修正") & (ev_df["Final7"])] if not ev_df.empty else ev_df
    if up.empty:
        lines.append("  上方修正: なし")
    else:
        lines.append(f"  上方修正 {len(up)} 件（{HOLD_NOTE}）")
        for r in up.sort_values("修正率%", ascending=False).to_dict("records"):
            star = " ★Final7" if r["Final7"] else ""
            lines.append(f"    {r['開示日']} {r['ティッカー']} {r['会社名'][:18]:<18} {r.get('指標', '営業利益')}予想 "
                         f"{r['修正率%']:+.1f}%（{r['旧予想(百万円)']:,}→{r['新予想(百万円)']:,}百万円）"
                         f"{rank_text(r.get('候補順位'))}{star}")
        lines.append("  ※ 検証上の優位性は小さく勝率は5割未満。購入時期の参考情報として扱う")
    if not dn.empty:
        lines.append(f"  Final7 下方修正 {len(dn)} 件（保有銘柄の確認用）")
        for r in dn.to_dict("records"):
            lines.append(f"    {r['開示日']} {r['ティッカー']} {r['会社名'][:18]} {r['修正率%']:+.1f}%")
    return "\n".join(lines)


TOP_RANK, MID_RANK = 100, 200          # 詳しく表示する順位 / 件数だけ示す区切り


def monthly_summary(month=None):
    """revision_log.csv から当月（開示日ベース）の上方修正を集計したレポート。monthly_monitor 用。
    配当スコア TOP_RANK 位以内（と Final7）だけを順位順に表示し、それより下は件数のみ。"""
    month = month or date.today().strftime("%Y-%m")
    if not LOG_FILE.exists():
        return f"■ 業績予想の上方修正（{month}）: 記録なし"
    log = pd.read_csv(LOG_FILE, dtype=str)
    m = log[log["開示日"].str.startswith(month)]
    up = m[m["種類"] == "上方修正"].copy()
    up["r"] = pd.to_numeric(up["修正率%"], errors="coerce")
    up["rank"] = pd.to_numeric(up["候補順位"].astype(str).str.extract(r"(\d+)")[0], errors="coerce")
    is7 = up["Final7"].astype(str) == "True"
    show = up[(up["rank"] <= TOP_RANK) | is7].sort_values(["rank", "r"], ascending=[True, False])
    lines = [f"■ 業績予想の上方修正（{month} 開示, 配当スコア {TOP_RANK}位以内）: {len(show)} 件（全 {len(up)} 件）"]
    for r in show.to_dict("records"):
        star = " ★Final7" if str(r["Final7"]) == "True" else ""
        lines.append(f"    {r['開示日']} {r['ティッカー']} {str(r['会社名'])[:18]:<18} {r['r']:+.1f}%"
                     f"{rank_text(r.get('候補順位'))}{star}")
    if not up.empty and show.empty:
        lines.append("    該当なし")
    rest = up.drop(show.index)
    if not rest.empty:
        mid = int(((rest["rank"] > TOP_RANK) & (rest["rank"] <= MID_RANK)).sum())
        low = int((rest["rank"] > MID_RANK).sum())
        na = int(rest["rank"].isna().sum())
        lines.append(f"  {TOP_RANK + 1}〜{MID_RANK}位: {mid} 件 / {MID_RANK + 1}位以下: {low} 件"
                     + (f" / 順位なし: {na} 件" if na else "") + f"（{LOG_FILE.name} 参照）")
    if not up.empty:
        lines.append("  ※ 購入時期の参考情報（優位性は小さく勝率5割未満）。修正率が極端な銘柄は会計変更等の可能性も確認")
    dn = m[(m["種類"] == "下方修正") & (m["Final7"].astype(str) == "True")]
    for r in dn.to_dict("records"):
        lines.append(f"  ⚠ Final7 下方修正: {r['開示日']} {r['ティッカー']} {r['会社名']} {float(r['修正率%']):+.1f}%")
    return "\n".join(lines)

def mail_subject(ev):
    """件名の件数を本文の表示対象（上方修正＋Final7下方修正）と一致させる。"""
    n_up = int((ev["種類"] == "上方修正").sum()) if not ev.empty else 0
    n_dn7 = int(((ev["種類"] == "下方修正") & ev["Final7"].astype(bool)).sum()) if not ev.empty else 0
    subj = f"【配当システム】上方修正ウォッチ {date.today():%m/%d} 上方{n_up}件"
    if n_dn7:
        subj += f" / Final7下方{n_dn7}件"
    return subj


def main():
    ap = argparse.ArgumentParser(description="業績予想の上方修正ウォッチ")
    ap.add_argument("--mail", action="store_true", help="イベントがあればメール送信（email_config.py を使用）")
    ap.add_argument("--days", type=int, help="前回確認日に関係なく、過去N日分を再確認")
    a = ap.parse_args()
    os.chdir(ROOT)
    report, ev = check_revisions(days=a.days)
    notify = (not ev.empty) and ((ev["種類"] == "上方修正").any() or ev["Final7"].astype(bool).any())
    if a.mail and notify:
        try:
            from email_config import SMTP_SERVER, SMTP_PORT, EMAIL_ADDRESS, EMAIL_PASSWORD, TO_EMAIL
            import smtplib
            from email.mime.text import MIMEText
            msg = MIMEText(report, "plain", "utf-8")
            msg["From"], msg["To"] = EMAIL_ADDRESS, TO_EMAIL
            msg["Subject"] = mail_subject(ev)
            with smtplib.SMTP(SMTP_SERVER, SMTP_PORT) as s:
                s.starttls()
                s.login(EMAIL_ADDRESS, EMAIL_PASSWORD)
                s.send_message(msg)
            print("メール送信しました。")
        except Exception as e:
            print(f"メール送信失敗: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
