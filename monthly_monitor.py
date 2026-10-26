# ==============================
# 【月末実行】長期安定配当株 月次監視スクリプト
# 実行タイミング：毎月末（例：月末最終営業日）
# 役割：Final7の7社のみをチェックし、異常があればメール通知
#        通常時は何もしない（ランキング再計算は行わない）
#
# 【改良】
# 追加1: Isolation Forestによる月次異常スコアリング
#         annualと同じ特徴量 + 株価変化率% + 配当変化率% を使用
# 追加2: 2回連続でモデル異常判定(flag=-1)→exclusion_candidate=true を final7.json に付与
#         （案A: 変化率2列を月次特徴量から除外／固定閾値-0.50は廃止）
# 追加3(案A-1): 株価連動4指標を Final7・背景とも現在株価で再計算（price_refresh.py）
#         flag=0 は「判定不能」（株価取得不可等）で連続判定には数えない
# ==============================

import yfinance as yf
from datetime import datetime
import pandas as pd
import numpy as np
import json
import os

from sklearn.ensemble import IsolationForest
from sklearn.preprocessing import RobustScaler
import warnings
warnings.filterwarnings("ignore", category=UserWarning)

try:
    import trade_timing
    TRADE_TIMING_ENABLED = True
except ImportError:
    TRADE_TIMING_ENABLED = False
    print("⚠️  trade_timing が見つかりません。売買タイミング判定はスキップします。")

from price_refresh import refresh_features, format_report

try:
    from email_config import SMTP_SERVER, SMTP_PORT, EMAIL_ADDRESS, EMAIL_PASSWORD, TO_EMAIL
    MAIL_ENABLED = True
except ImportError:
    MAIL_ENABLED = False
    print("⚠️  email_config が見つかりません。メール通知はスキップします。")

# ========= 設定 =========
OUTPUT_DIR     = "output"
FINAL7_JSON    = os.path.join(OUTPUT_DIR, "final7.json")
MONITOR_LOG    = os.path.join(OUTPUT_DIR, "monitor_log.xlsx")

# ========= アラート閾値 =========
DIV_DROP_THRESHOLD    = -0.20   # 配当が前年比20%以上減でアラート
PRICE_DROP_THRESHOLD  = -0.30   # 株価が選定時から30%以上下落でアラート
ANOMALY_FEATURES_BASE = [
    "利回り%(3年平均)", "配当性向%(複数年平均)", "ROE%(複数年平均)",
    "DOE%", "PBR", "理論利回り%", "実質PBR倍率",
    "売上成長率%", "負債比率",
]
# 案A: 変化率2列(株価変化率%/配当変化率%)は背景を0固定にせざるを得ず
#      選定日からの時間経過でFinal7が全社ドリフト→誤検知の原因。月次異常検知はファンダ指標のみで実施。
ANOMALY_FEATURES_MONTHLY = list(ANOMALY_FEATURES_BASE)


# ========= メール通知 =========
def send_alert(subject, body):
    if not MAIL_ENABLED:
        print(f"[メール省略] {subject}\n{body}")
        return
    import smtplib
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    msg = MIMEMultipart()
    msg["From"]    = EMAIL_ADDRESS
    msg["To"]      = TO_EMAIL
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain", "utf-8"))
    server = smtplib.SMTP(SMTP_SERVER, SMTP_PORT)
    server.starttls()
    server.login(EMAIL_ADDRESS, EMAIL_PASSWORD)
    server.send_message(msg)
    server.quit()


# ========= Final7 JSONを読み込み =========
if not os.path.exists(FINAL7_JSON):
    print("❌ final7.json が見つかりません。先に annual_select.py を実行してください。")
    exit()

with open(FINAL7_JSON, "r", encoding="utf-8") as f:
    final7_data = json.load(f)

selected_date = final7_data["selected_date"]
tickers       = final7_data["tickers"]
details       = {d["ティッカー"]: d for d in final7_data["details"]}

today = datetime.today()
print(f"\n{'='*60}")
print(f"【月次監視】{today.strftime('%Y年%m月%d日')}")
print(f"選定日: {selected_date}  /  監視銘柄: {len(tickers)} 社")
print(f"{'='*60}")


# ==============================
# 各銘柄チェック
# ==============================
alerts   = []
ok_list  = []
log_rows = []

for t in tickers:
    base   = details[t]
    issues = []

    try:
        stock = yf.Ticker(t)
        info  = stock.info

        # ----- 上場廃止チェック -----
        if not info or info.get("regularMarketPrice") is None:
            issues.append("⚠️ 上場廃止または取引停止の可能性")

        # ----- 配当データ取得 -----
        div = stock.dividends
        current_year_div  = 0
        last_year_div_now = 0

        if not div.empty:
            df_div = div.to_frame(name="dividend")
            df_div["year"] = df_div.index.year
            yearly_div = df_div.groupby("year")["dividend"].sum().to_dict()
            current_year_div  = yearly_div.get(today.year, 0)
            last_year_div_now = yearly_div.get(today.year - 1, 0)
        else:
            issues.append("⚠️ 配当データなし（配当停止の可能性）")

        # ----- 配当大幅減チェック -----
        base_div = base.get("確定配当(前年)", 0)
        div_change_pct = 0.0
        if base_div > 0 and last_year_div_now > 0:
            div_change_pct = (last_year_div_now - base_div) / base_div
            if div_change_pct <= DIV_DROP_THRESHOLD:
                issues.append(
                    f"⚠️ 配当大幅減: {base_div:.2f}→{last_year_div_now:.2f}"
                    f"（{div_change_pct*100:.1f}%）"
                )

        # ----- 株価大幅下落チェック -----
        current_price = info.get("currentPrice") or 0
        base_price    = base.get("株価", 0)
        price_change_pct = 0.0
        if base_price > 0 and current_price > 0:
            price_change_pct = (current_price - base_price) / base_price
            if price_change_pct <= PRICE_DROP_THRESHOLD:
                issues.append(
                    f"⚠️ 株価大幅下落: {base_price:.0f}→{current_price:.0f}"
                    f"（{price_change_pct*100:.1f}%）"
                )

        # ----- 月次Isolation Forest用の特徴量行を構築 -----
        monthly_row = {}
        for col in ANOMALY_FEATURES_BASE:
            monthly_row[col] = base.get(col, 0) or 0
        monthly_row["株価変化率%"]  = round(price_change_pct * 100, 2)
        monthly_row["配当変化率%"]  = round(div_change_pct  * 100, 2)

        # ----- 結果まとめ -----
        status = "✅ 異常なし" if not issues else "🔴 要確認"
        entry = {
            "ティッカー":     t,
            "会社名":         base.get("会社名", ""),
            "選定時株価":     base_price,
            "現在株価":       round(current_price, 0),
            "株価変化率%":    round(price_change_pct * 100, 1),
            "選定時配当":     base_div,
            "直近確定配当":   round(last_year_div_now, 2),
            "配当変化率%":    round(div_change_pct * 100, 1),
            "ステータス":     status,
            "問題内容":       " / ".join(issues) if issues else "",
            "確認日":         today.strftime("%Y-%m-%d"),
            # Isolation Forest用（後で一括計算して上書き）
            "monthly_anomaly_score": 0.0,
            "monthly_anomaly_flag":  0,
        }
        # 特徴量も一時保存
        entry["_monthly_row"] = monthly_row

        log_rows.append(entry)

        if issues:
            alerts.append((t, base.get("会社名", ""), issues))
            print(f"🔴 {t} {base.get('会社名','')} → {' / '.join(issues)}")
        else:
            ok_list.append(t)
            print(f"✅ {t} {base.get('会社名','')} → 異常なし")

    except Exception as e:
        msg = f"❌ データ取得エラー: {e}"
        print(f"{t}: {msg}")
        alerts.append((t, base.get("会社名", ""), [msg]))
        log_rows.append({
            "ティッカー": t, "会社名": base.get("会社名", ""),
            "ステータス": "❌ エラー", "問題内容": msg,
            "確認日": today.strftime("%Y-%m-%d"),
            "monthly_anomaly_score": 0.0,
            "monthly_anomaly_flag":  0,
            "_monthly_row": {},
        })


# ==============================
# 【追加1・改良10】月次 Isolation Forest スコアリング（業種別相対評価）
#
# 設計：
#   AllCandidates（annual全候補）を背景母集団として業種グループを構築
#   Final7の各銘柄を、同業種の背景データと合わせて業種内相対評価
#   業種サンプルが MIN_SECTOR_SAMPLES 未満の場合は全体モデルにフォールバック
# ==============================
MIN_SECTOR_SAMPLES = 10

print("\n月次異常スコアを計算中...")

ANNUAL_RESULT_FILE = os.path.join(OUTPUT_DIR, "annual_result.xlsx")
background_df = pd.DataFrame()
if os.path.exists(ANNUAL_RESULT_FILE):
    try:
        background_df = pd.read_excel(ANNUAL_RESULT_FILE, sheet_name="AllCandidates")
    except Exception:
        pass

refresh_report = None

# 月次行をDataFrameに
monthly_feature_rows = [r["_monthly_row"] for r in log_rows if r.get("_monthly_row")]
monthly_tickers      = [r["ティッカー"]    for r in log_rows if r.get("_monthly_row")]

if monthly_feature_rows:
    df_monthly = pd.DataFrame(monthly_feature_rows, index=monthly_tickers)

    # Final7の業種情報をdetailsから取得
    ticker_sector = {t: details[t].get("業種", "") for t in monthly_tickers}

    # ── 【案A-1】株価連動4指標を現在株価で再計算（Final7・背景とも） ──
    if not background_df.empty:
        f7_src = pd.DataFrame([details[t] for t in monthly_tickers])
        bg_new, f7_new, refresh_report = refresh_features(background_df, f7_src, selected_date)
        print(format_report(refresh_report))
        background_df = bg_new
        f7_new = f7_new.set_index("ティッカー")
        for col in ANOMALY_FEATURES_MONTHLY:
            if col in f7_new.columns:
                df_monthly[col] = f7_new.loc[monthly_tickers, col].values

if monthly_feature_rows and refresh_report and refresh_report["status"] == "abort":
    # 取得成功率不足：誤った相対評価で連続判定を進めないよう当月はスコアリング中止
    for r in log_rows:
        r["monthly_anomaly_score"] = np.nan
        r["monthly_anomaly_flag"]  = 0
    print("🛑 株価取得成功率不足のため月次異常スコアリングを中止（全社 flag=0）")
elif monthly_feature_rows:
    # ── 全体モデル（フォールバック用） ──────────────────────────
    if not background_df.empty:
        use_base = [c for c in ANOMALY_FEATURES_BASE if c in background_df.columns]
        bg_global = background_df[use_base].copy().fillna(0)
        combined_global = pd.concat(
            [bg_global, df_monthly[ANOMALY_FEATURES_MONTHLY].fillna(0)],
            ignore_index=False
        )
    else:
        combined_global = df_monthly[ANOMALY_FEATURES_MONTHLY].fillna(0)

    use_cols_global = [c for c in ANOMALY_FEATURES_MONTHLY if c in combined_global.columns]
    X_global = combined_global[use_cols_global].fillna(0)
    scaler_g = RobustScaler()
    X_global_scaled = scaler_g.fit_transform(X_global)
    iso_global = IsolationForest(n_estimators=300, contamination=0.05, random_state=42, n_jobs=-1)
    iso_global.fit(X_global_scaled)
    n = len(df_monthly)
    global_scores_m = iso_global.score_samples(X_global_scaled[-n:])
    global_flags_m  = iso_global.predict(X_global_scaled[-n:])

    # まずグローバルスコアをセット
    for i, t in enumerate(monthly_tickers):
        for r in log_rows:
            if r["ティッカー"] == t:
                r["monthly_anomaly_score"] = round(float(global_scores_m[i]), 4)
                r["monthly_anomaly_flag"]  = int(global_flags_m[i])
                break

    # ── 業種別モデル（背景データがある場合のみ） ────────────────
    sector_model_applied = []
    sector_fallback      = []

    if not background_df.empty and "業種" in background_df.columns:
        for t in monthly_tickers:
            sector = ticker_sector.get(t, "")
            if not sector:
                sector_fallback.append(t)
                continue

            bg_sector = background_df[background_df["業種"] == sector]
            if len(bg_sector) < MIN_SECTOR_SAMPLES:
                sector_fallback.append(t)
                continue

            # 業種背景データ + 当該銘柄の月次データを結合
            use_base_s = [c for c in ANOMALY_FEATURES_BASE if c in bg_sector.columns]
            bg_s = bg_sector[use_base_s].copy().fillna(0)

            ticker_row = df_monthly.loc[[t]][ANOMALY_FEATURES_MONTHLY].fillna(0)
            combined_s = pd.concat([bg_s, ticker_row], ignore_index=False)

            use_cols_s = [c for c in ANOMALY_FEATURES_MONTHLY if c in combined_s.columns]
            X_s = combined_s[use_cols_s].fillna(0)
            scaler_s = RobustScaler()
            X_s_scaled = scaler_s.fit_transform(X_s)

            iso_s = IsolationForest(n_estimators=300, contamination=0.05, random_state=42, n_jobs=-1)
            iso_s.fit(X_s_scaled)

            # 末尾1行（当該銘柄）のスコアを取得
            score_s = iso_s.score_samples(X_s_scaled[[-1]])[0]
            flag_s  = iso_s.predict(X_s_scaled[[-1]])[0]

            for r in log_rows:
                if r["ティッカー"] == t:
                    r["monthly_anomaly_score"] = round(float(score_s), 4)
                    r["monthly_anomaly_flag"]  = int(flag_s)
                    break
            sector_model_applied.append(f"{t}({sector})")
    else:
        sector_fallback = monthly_tickers[:]

    print(f"✅  月次異常スコア計算完了")
    if sector_model_applied:
        print(f"   業種別モデル適用: {', '.join(sector_model_applied)}")
    if sector_fallback:
        print(f"   全体モデルフォールバック: {', '.join(sector_fallback)}")


# 【案A-1】Final7で株価取得不可/異常値の銘柄は当月判定不能（flag=0）
if refresh_report and refresh_report["f7_unreliable"]:
    for r in log_rows:
        if r["ティッカー"] in refresh_report["f7_unreliable"]:
            r["monthly_anomaly_flag"] = 0
            r["問題内容"] = (r.get("問題内容") or "") + " / ⚠️株価取得不可のため月次判定不能"


# ==============================
# 【追加2】連続異常チェック → exclusion_candidate付与
# 前回（今日より前の直近確認日）と今回の monthly_anomaly_flag がともに -1 ならフラグ
# ==============================
exclusion_candidates = []

if os.path.exists(MONITOR_LOG):
    try:
        df_prev_log = pd.read_excel(MONITOR_LOG)
        # 各ティッカーの直近1回分のスコアを取得
        if "monthly_anomaly_flag" in df_prev_log.columns and "確認日" in df_prev_log.columns:
            df_prev_log["確認日"] = pd.to_datetime(df_prev_log["確認日"])
            # 同日再実行を「前回」と数えないよう、今日より前の行に限定
            df_prev_log = df_prev_log[df_prev_log["確認日"] < pd.Timestamp(today.date())]
            prev_latest_flag = (
                df_prev_log.sort_values("確認日")
                .groupby("ティッカー")
                .last()["monthly_anomaly_flag"]
                .to_dict()
            )
            for r in log_rows:
                t = r["ティッカー"]
                prev_flag  = prev_latest_flag.get(t, 1)   # 未知は正常(1)扱い
                curr_flag  = r.get("monthly_anomaly_flag", 1)
                curr_score = r.get("monthly_anomaly_score", 0.0)
                # 案A後: モデル自身の外れ値判定(flag==-1)が2回連続 → exclusion_candidate
                if prev_flag == -1 and curr_flag == -1:
                    exclusion_candidates.append(t)
                    r["問題内容"] = (r.get("問題内容") or "") + \
                        f" / ⚠️連続異常検知(flag=-1×2, score:{curr_score:.4f})"
                    r["ステータス"] = "🔴 要確認"
    except Exception as e:
        print(f"⚠️  前回ログ読み込みエラー: {e}")

# final7.jsonにexclusion_candidateフラグを付与
if exclusion_candidates:
    print(f"\n🚨 連続異常検知 → exclusion_candidate付与: {exclusion_candidates}")
    for d in final7_data["details"]:
        if d["ティッカー"] in exclusion_candidates:
            d["exclusion_candidate"] = True
            d["exclusion_reason"] = f"monthly連続異常 ({today.strftime('%Y-%m-%d')})"
        else:
            d.pop("exclusion_candidate", None)
            d.pop("exclusion_reason", None)
    with open(FINAL7_JSON, "w", encoding="utf-8") as f:
        json.dump(final7_data, f, ensure_ascii=False, indent=2)
    print(f"✅  final7.json更新: exclusion_candidate={exclusion_candidates}")
else:
    # 前回のフラグをリセット（連続でなくなった場合）
    changed = False
    for d in final7_data["details"]:
        if "exclusion_candidate" in d:
            d.pop("exclusion_candidate", None)
            d.pop("exclusion_reason", None)
            changed = True
    if changed:
        with open(FINAL7_JSON, "w", encoding="utf-8") as f:
            json.dump(final7_data, f, ensure_ascii=False, indent=2)


# ==============================
# ログ保存（_monthly_row列を除いてExcelに追記）
# ==============================
for r in log_rows:
    r.pop("_monthly_row", None)

df_log = pd.DataFrame(log_rows)

if os.path.exists(MONITOR_LOG):
    df_existing = pd.read_excel(MONITOR_LOG)
    # 同日再実行時は当日分を置き換え（重複行防止）
    today_str = today.strftime("%Y-%m-%d")
    df_existing = df_existing[df_existing["確認日"].astype(str).str[:10] != today_str]
    df_log = pd.concat([df_existing, df_log], ignore_index=True)

df_log.to_excel(MONITOR_LOG, index=False)


# ==============================
# メール通知
# ==============================
print(f"\n{'='*60}")

# ==============================
# 売買タイミング判定
# ==============================
timing_changed  = False
timing_report   = ""
exclusion_timing_report = ""
if TRADE_TIMING_ENABLED:
    # 連続異常検知銘柄の緊急売りタイミング（exclusion_candidate 確定月に即時実行）
    if exclusion_candidates:
        print("\n連続異常検知銘柄の売りタイミングを判定中...")
        exclusion_timing_report = trade_timing.analyze_exclusion_timing(
            exclusion_candidates, details
        )
        print(exclusion_timing_report)

    # Final7 入れ替わり時の売り買いタイミング（年次選定変更を検出）
    print("\n売買タイミング判定を実行中...")
    timing_changed, timing_report = trade_timing.analyze_trade_timing()
    print(timing_report)

# ==============================
# 業績予想の上方修正（revision_watch.py）
# ==============================
revision_report = ""
try:
    import revision_watch
    revision_watch.check_revisions(verbose=False)      # 日次タイマー未実行分を補完
    revision_report = revision_watch.monthly_summary(today.strftime("%Y-%m"))
    print(revision_report)
except Exception as e:
    revision_report = f"■ 業績予想の上方修正: 取得失敗（{type(e).__name__}: {e}）"
    print(revision_report)

# anomaly scoreサマリー
score_lines = ["■ 月次異常スコア（低いほど異常度高）"]
for r in log_rows:
    _f = r.get("monthly_anomaly_flag")
    flag_str = "⚠️異常" if _f == -1 else ("判定不能" if _f == 0 else "正常")
    score_lines.append(
        f"  {r['ティッカー']} {r.get('会社名',''):<25} "
        f"score:{r.get('monthly_anomaly_score', 0.0):>8.4f}  [{flag_str}]"
    )
if refresh_report:
    score_lines.append(format_report(refresh_report))
score_summary = "\n".join(score_lines)
print(score_summary)

if exclusion_candidates:
    excl_names = [details[t].get("会社名", t) for t in exclusion_candidates]
    print(f"\n🚨 次回年次選定除外候補: {', '.join(excl_names)}")

if alerts or exclusion_candidates:
    print(f"\n🔴 要確認: {len(alerts)} 社  /  ✅ 異常なし: {len(ok_list)} 社")
    lines = [f"【月次監視】{today.strftime('%Y年%m月%d日')} - 要確認あり\n"]
    for t, name, issues in alerts:
        lines.append(f"■ {t} {name}")
        for iss in issues:
            lines.append(f"  {iss}")
        lines.append("")
    if exclusion_candidates:
        lines.append("=" * 40)
        lines.append("🚨 次回年次選定 除外候補（連続異常検知）")
        for t in exclusion_candidates:
            lines.append(f"  {t} {details[t].get('会社名', '')}")
        lines.append("")
    lines.append(score_summary)
    if exclusion_timing_report:
        lines.append(exclusion_timing_report)
    if timing_changed:
        lines.append(timing_report)
    if revision_report:
        lines.append("\n" + revision_report)
    lines.append(f"\n監視ログ: {MONITOR_LOG}")
    body = "\n".join(lines)
    send_alert(f"【配当システム】{today.strftime('%Y年%m月')} 要確認銘柄あり", body)
    print("⚡ アラートメール送信しました。")
else:
    print(f"✅ 全{len(ok_list)}社 異常なし。")
    # 異常なしでもスコアサマリーはメール送信
    body = (
        f"【月次監視】{today.strftime('%Y年%m月%d日')} - 全社異常なし\n\n"
        + score_summary
        + (("\n" + exclusion_timing_report) if exclusion_timing_report else "")
        + (("\n" + timing_report) if timing_changed else "")
        + (("\n\n" + revision_report) if revision_report else "")
        + f"\n\n監視ログ: {MONITOR_LOG}"
    )
    send_alert(f"【配当システム】{today.strftime('%Y年%m月')} 月次監視完了", body)

print(f"ログ保存: {MONITOR_LOG}")
print("完了。")
