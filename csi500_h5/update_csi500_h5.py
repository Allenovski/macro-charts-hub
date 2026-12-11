"""510500 中证500ETF · H5_tri 三核等权策略每日增量更新、信号判定与出图引擎。

零 akshare 依赖（仅用 requests + pandas + numpy + matplotlib），跨 Windows/Linux 无头运行，
供 Dot 机器人每日收盘后或次日开盘前调用，输出高清看板 PNG 与结构化买卖操作提醒。
"""
from __future__ import annotations

import json
import math
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch
import numpy as np
import pandas as pd
import requests

MODULE_DIR = Path(__file__).resolve().parent
SEED_PATH = MODULE_DIR / "data" / "seed_daily.csv.gz"
TZ_BJ = ZoneInfo("Asia/Shanghai")
RESET_DATE = pd.Timestamp("2015-12-31")
TOL = 1e-9

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
}


def http_get(url: str, params: dict, timeout: tuple[int, int] = (8, 20), attempts: int = 3) -> requests.Response:
    last_exc = None
    for i in range(attempts):
        try:
            r = requests.get(url, params=params, headers=HEADERS, timeout=timeout)
            r.raise_for_status()
            return r
        except Exception as exc:
            last_exc = exc
            if i < attempts - 1:
                time.sleep(1.0 * (i + 1))
    raise RuntimeError(f"请求失败 {url}: {last_exc}")


def fetch_tencent_kline(symbol: str, start: str, end: str, count: int = 160, adj: str = "") -> list[list]:
    """拉取腾讯日K线。adj='hfq' 时仅接受明确标为 hfqday 的后复权日线。"""
    param = f"{symbol},day,{start},{end},{count},{adj}"
    r = http_get("https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get",
                 params={"param": param}, timeout=(8, 15))
    data = r.json()["data"][symbol]
    key = "hfqday" if adj == "hfq" else "day"
    rows = data.get(key)
    if not rows:
        raise ValueError(f"腾讯接口未返回 {symbol} ({key}) 数据")
    return rows


def fetch_eastmoney_margin(page_size: int = 120) -> pd.Series:
    """拉取东财全市场融资余额（单位：亿元），与 ak.stock_margin_account_info 同源同口径。"""
    r = http_get("https://datacenter-web.eastmoney.com/api/data/v1/get", params={
        "reportName": "RPTA_WEB_MARGIN_DAILYTRADE",
        "columns": "STATISTICS_DATE,FIN_BALANCE",
        "pageNumber": "1",
        "pageSize": str(page_size),
        "sortColumns": "STATISTICS_DATE",
        "sortTypes": "-1",
    }, timeout=(8, 20))
    payload = r.json()
    if not payload.get("success") or not payload.get("result", {}).get("data"):
        raise ValueError("东财两融接口未返回有效数据")
    rows = payload["result"]["data"]
    df = pd.DataFrame(rows)
    df["date"] = pd.to_datetime(df["STATISTICS_DATE"]).dt.normalize()
    df["financing"] = pd.to_numeric(df["FIN_BALANCE"], errors="coerce")
    return df.dropna(subset=["date", "financing"]).drop_duplicates("date").set_index("date")["financing"].sort_index()


def fetch_online_updates(cached: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """基于本地缓存增量拉取最新数据并做无接缝校验。"""
    now_bj = datetime.now(TZ_BJ).date()
    end_str = (now_bj + timedelta(days=2)).isoformat()
    last_cached = cached.index[-1].date()
    # 成交额与上证指数拉取最近 120 自然日（含重叠校验）；510500 后复权拉取近 2.2 年确保 MA120 无复权接缝
    start_short = (min(last_cached, now_bj) - timedelta(days=90)).isoformat()
    start_etf = (now_bj - timedelta(days=800)).isoformat()

    issues = []
    out = cached.copy()

    def ensure_dates(new_idx: pd.DatetimeIndex):
        nonlocal out
        union = out.index.union(new_idx).sort_values()
        if len(union) != len(out):
            out = out.reindex(union)

    # 1. 上证/深证 A 股成交额（腾讯 row[8] 单位为万元，/1e4 得亿元）与上证指数收盘
    for sym, col, mode in (
        ("sh000002", "amount_sh", "amount"),
        ("sz399107", "amount_sz", "amount"),
        ("sh000001", "index_sh", "close"),
    ):
        try:
            rows = fetch_tencent_kline(sym, start_short, end_str, count=160, adj="")
            parsed = {}
            for row in rows:
                d = pd.Timestamp(row[0])
                if mode == "amount":
                    if len(row) > 8 and row[8] not in ("", None):
                        parsed[d] = float(row[8]) / 1e4
                else:
                    parsed[d] = float(row[2])
            s = pd.Series(parsed, dtype=float).sort_index()
            ensure_dates(s.index)
            out.loc[s.index, col] = s
        except Exception as exc:
            issues.append(f"{sym}: {exc}")

    # 2. 510500 后复权日线（整段近 2.2 年替换；若历史分红导致复权比例整体缩放，自动对齐更早历史）
    try:
        rows = fetch_tencent_kline("sh510500", start_etf, end_str, count=640, adj="hfq")
        etf = pd.DataFrame(
            [(pd.Timestamp(r[0]), float(r[1]), float(r[3]), float(r[4]), float(r[2])) for r in rows],
            columns=["date", "etf_open", "etf_high", "etf_low", "etf_close"],
        ).drop_duplicates("date").set_index("date").sort_index()
        overlap = out.index.intersection(etf.index)
        overlap = overlap[out.loc[overlap, "etf_close"].notna() & etf.loc[overlap, "etf_close"].notna()]
        if len(overlap) >= 5:
            ratios = etf.loc[overlap, "etf_close"] / out.loc[overlap, "etf_close"]
            med_ratio = float(ratios.median())
            if abs(med_ratio - 1.0) > 1e-3:
                # 510500 发生分红导致后复权基数同比缩放，统一缩放更早历史以保持 MA120 无跳变
                earlier = out.index < etf.index[0]
                for c in ("etf_open", "etf_high", "etf_low", "etf_close"):
                    out.loc[earlier, c] = out.loc[earlier, c] * med_ratio
        ensure_dates(etf.index)
        for c in ("etf_open", "etf_high", "etf_low", "etf_close"):
            out.loc[etf.index, c] = etf[c]
    except Exception as exc:
        issues.append(f"sh510500_hfq: {exc}")

    # 3. 沪深两市融资余额（亿元）
    try:
        fin = fetch_eastmoney_margin(page_size=120)
        ensure_dates(fin.index)
        out.loc[fin.index, "financing"] = fin
    except Exception as exc:
        issues.append(f"eastmoney_margin: {exc}")

    out.index.name = "date"
    out = out.sort_index()
    return out, {"failed_sources": issues}


def rolling_rank(s: pd.Series, window: int = 250, minimum: int = 12) -> pd.Series:
    r = s.rolling(window, min_periods=minimum)
    return (100.0 * (r.rank(method="average") - 1.0) / (r.count() - 1.0)).where(s.notna())


def compute_h5_tri(df: pd.DataFrame) -> pd.DataFrame:
    """严格复刻 R2/R3 三因子纯净情绪与 510500 H5_tri（组合3+5+6B 等权）每日信号。"""
    inputs = pd.DataFrame({
        "turnover": df["amount_sh"] + df["amount_sz"],
        "leverage": df["financing"].diff(5),
        "momentum": df["index_sh"] / df["index_sh"].rolling(20).mean() - 1.0,
    }, index=df.index)
    weights = pd.Series({"turnover": 0.20, "leverage": 0.15, "momentum": 0.10})
    weights = weights / weights.sum()

    ranked = inputs.apply(rolling_rank, args=(250, 12))
    out = pd.DataFrame(index=df.index)
    out["etf_close"] = df["etf_close"]
    out["index_sh"] = df["index_sh"]
    out["turnover_total"] = inputs["turnover"]
    out["financing"] = df["financing"]
    out["rank_turnover"] = ranked["turnover"]
    out["rank_leverage"] = ranked["leverage"]
    out["rank_momentum"] = ranked["momentum"]
    out["raw"] = ranked.mul(weights).sum(axis=1, min_count=3)
    out["score"] = out["raw"].ewm(span=3, adjust=False, ignore_na=True).mean().where(out["raw"].notna())

    s = out["score"]
    prev = s.shift()
    up = s > prev
    valid = s.notna()
    active = pd.Series(s.index >= RESET_DATE, index=s.index)

    quotes = df["etf_close"].dropna()
    ma120 = quotes.rolling(120).mean().reindex(s.index)
    low20 = quotes.rolling(20).min().reindex(s.index)
    high20 = quotes.rolling(20).max().reindex(s.index)
    out["ma120"] = ma120

    def cross_down(level: float) -> pd.Series:
        return (prev >= level) & (s < level)

    def state(buy: pd.Series, sell: pd.Series, initial: float = 0.0, ready: pd.Series = valid) -> pd.Series:
        eligible = ready & active
        sw = pd.Series(np.nan, index=s.index)
        sw.loc[eligible & buy] = 1.0
        sw.loc[eligible & sell] = 0.0
        return sw.ffill().fillna(initial).where(eligible)

    low10, high10 = s.rolling(10).min(), s.rolling(10).max()
    bull, bear = df["etf_close"] > ma120, df["etf_close"] <= ma120
    buy3 = (bull & ((s < 35.0) | ((s.rolling(5).min() < 40.0) & up))) | (bear & (low10 < 12.0) & up)
    sell3 = (bull & (high10 > 90.0) & cross_down(85.0)) | (bear & (s > 58.0))
    out["s3"] = state(buy3, sell3, initial=0.0, ready=valid & ma120.notna())

    buy5 = df["etf_close"].le(low20) & (s < 35.0) & (s > s.rolling(20).min() + 8.0)
    sell5_div = df["etf_close"].ge(high20) & (s > 65.0) & (s < s.rolling(20).max() - 8.0)
    armed = pd.Series(np.nan, index=s.index).mask(s > 85.0, 1.0).mask(cross_down(80.0), 0.0).ffill()
    sell5 = sell5_div | (armed.shift().eq(1.0) & cross_down(80.0))
    out["s5"] = state(buy5, sell5, initial=0.0, ready=valid & low20.notna())

    trn, lev, mom = out["rank_turnover"], out["rank_leverage"], out["rank_momentum"]
    exit6 = (lev > 85.0) & (trn > 85.0) & (mom < mom.shift()) & (mom.shift() < mom.shift(2))
    out["s6b"] = state(s < 40.0, exit6, initial=1.0, ready=valid)

    out["h5_tri"] = (out["s3"] + out["s5"] + out["s6b"]) / 3.0
    out["bull"] = bull
    out["buy3"], out["sell3"] = buy3, sell3
    out["buy5"], out["sell5"] = buy5, sell5
    out["buy6b"], out["sell6b"] = (s < 40.0), exit6
    return out


def verify_reference_day(sig: pd.DataFrame) -> None:
    """用已封存 R3 验收基线 (2026-12-09) 做零偏差自检。"""
    ref = pd.Timestamp("2026-12-09")
    if ref not in sig.index:
        return
    r = sig.loc[ref]
    if abs(float(r["score"]) - 38.76) > 0.05 or abs(float(r["h5_tri"]) - 1.0 / 3.0) > 1e-6:
        raise AssertionError(
            f"2026-12-09 基线自检偏离！score={r['score']:.4f} (期望 ~38.76), h5_tri={r['h5_tri']:.4f} (期望 0.3333)"
        )


def mood_zone(score: float) -> str:
    if score < 20:
        return "冰点 [0,20)"
    if score < 40:
        return "低迷 [20,40)"
    if score < 60:
        return "中性 [40,60)"
    if score < 80:
        return "活跃 [60,80)"
    return "过热 [80,100]"


def build_decision_payload(sig: pd.DataFrame, df_raw: pd.DataFrame) -> dict:
    """生成给 Dot 机器人直接消费的结构化买卖决策与中文播报文本。"""
    valid_sig = sig.dropna(subset=["h5_tri"])
    if len(valid_sig) < 2:
        raise ValueError("有效信号样本不足")

    latest_price_date = df_raw["etf_close"].dropna().index[-1]
    sig_date = valid_sig.index[-1]
    prev_date = valid_sig.index[-2]
    margin_pending = latest_price_date > sig_date

    cur = valid_sig.loc[sig_date]
    prev = valid_sig.loc[prev_date]

    target = float(cur["h5_tri"])
    prev_target = float(prev["h5_tri"])
    t2_target = prev_target

    changes = valid_sig[valid_sig["h5_tri"].diff().abs().gt(TOL) | valid_sig["h5_tri"].shift().isna()]
    last_change_date = changes.index[-1]

    delta = target - prev_target
    if abs(delta) > TOL:
        action_required = True
        action_type = "BUY_UP" if delta > 0 else "SELL_DOWN"
    else:
        action_required = False
        action_type = "HOLD"

    s3, s5, s6b = int(round(cur["s3"])), int(round(cur["s5"])), int(round(cur["s6b"]))
    p3, p5, p6b = int(round(prev["s3"])), int(round(prev["s5"])), int(round(prev["s6b"]))

    def sw_tag(name: str, val: int, pval: int) -> str:
        chg = "（今日新开▲）" if val > pval else ("（今日关闭▼）" if val < pval else "")
        return f"{name}={'开(1)' if val else '关(0)'}{chg}"

    regime_str = "多头(收盘>MA120)" if bool(cur["bull"]) else "空头(收盘≤MA120)"
    score_val = float(cur["score"])
    zone = mood_zone(score_val)
    close_sig = float(cur["etf_close"])
    close_latest = float(df_raw.loc[latest_price_date, "etf_close"])
    ma120_val = float(cur["ma120"])

    # 具体存量与月度定投操作指引
    if action_type == "BUY_UP":
        headline = f"🚨【510500 触发变档加仓】{prev_target:.1%} → {target:.1%}（下一交易日开盘执行）"
        core_action = (
            f"下一交易日 09:30 开盘，将 510500 权益仓位从 {prev_target:.1%} 提升至 {target:.1%} "
            f"（剩余 {1 - target:.1%} 留存场内货基/短债）。"
        )
        park_tip = f"若使用模式A(H5_park)：趁本次变档，把近月攒在货基里的新钱一并并入账户，整体按 {target:.1%} 权益 / {1 - target:.1%} 货基配置。"
    elif action_type == "SELL_DOWN":
        headline = f"🚨【510500 触发变档减仓】{prev_target:.1%} → {target:.1%}（下一交易日开盘执行）"
        core_action = (
            f"下一交易日 09:30 开盘，将 510500 权益仓位从 {prev_target:.1%} 降至 {target:.1%}，"
            f"减仓资金转入场内货基/短债（总防守比例 {1 - target:.1%}）。"
        )
        park_tip = f"若使用模式A(H5_park)：本次变档同步整合账户，整体调整为 {target:.1%} 权益 / {1 - target:.1%} 货基。"
    else:
        headline = f"✅【510500 维持原档】目标仓位继续保持 {target:.1%}（无需调仓）"
        core_action = f"今日未触发变档，存量仓位继续持有自然漂移，0 交易、0 手续费（上次变档：{last_change_date.strftime('%Y-%m-%d')}）。"
        park_tip = "若近期发薪定投：模式A(H5_park) 直接把新钱买货基/短债，等下次变档再统一调仓。"

    if score_val >= 60.0:
        no_hot_tip = f"模式B(H5_no_hot60)：当前情绪 {score_val:.1f} ≥ 60（{zone}），若今日发薪暂不追买 ETF，新钱先存货基等回落 <60 或变档。"
    elif target <= TOL:
        no_hot_tip = "模式B(H5_no_hot60)：当前目标权益 0%，若今日发薪新钱全部存货基。"
    else:
        no_hot_tip = f"模式B(H5_no_hot60)：当前情绪 {score_val:.1f} < 60，若今日发薪可按 {target:.1%} 买 510500 / {1 - target:.1%} 存货基（绝不卖存量）。"

    margin_note = ""
    if margin_pending:
        margin_note = (
            f"\n⚠️ 数据滞后提示：{latest_price_date.strftime('%Y-%m-%d')} 收盘价已更新（510500后复权 {close_latest:.3f}），"
            f"但当日融资余额尚未发布，本信号基于最近完整交易日 {sig_date.strftime('%Y-%m-%d')}；"
            f"建议次日开盘前 08:50 复跑确认最终信号。"
        )
    overheat_note = ""
    if score_val >= 80.0:
        overheat_note = "\n⚠️ 高位复核提醒：三因子情绪已超 80，建议同步核对原版全分项收盘图防分歧。"

    bot_message = (
        f"{headline}\n"
        f"• 信号收盘日：{sig_date.strftime('%Y-%m-%d')} | 510500后复权：{close_sig:.3f} vs MA120 {ma120_val:.3f}（{regime_str}）\n"
        f"• 三因子情绪：{score_val:.2f}（{zone}）｜成交分位 {cur['rank_turnover']:.1f} / 融资分位 {cur['rank_leverage']:.1f} / 动量分位 {cur['rank_momentum']:.1f}\n"
        f"• 三核开关：{sw_tag('组合3-MA120', s3, p3)} ｜ {sw_tag('组合5-背离', s5, p5)} ｜ {sw_tag('组合6B-逃顶', s6b, p6b)}\n"
        f"• 保守核对(T+2目标)：{t2_target:.1%}\n"
        f"• 执行指令：{core_action}\n"
        f"• 月度新钱：{park_tip}\n"
        f"  {no_hot_tip}{margin_note}{overheat_note}"
    )

    return {
        "asset": "510500",
        "asset_name": "中证500ETF",
        "strategy": "H5_tri",
        "signal_date": sig_date.strftime("%Y-%m-%d"),
        "latest_price_date": latest_price_date.strftime("%Y-%m-%d"),
        "margin_pending": bool(margin_pending),
        "action_required": bool(action_required),
        "action_type": action_type,
        "prev_target_weight": round(prev_target, 4),
        "target_weight": round(target, 4),
        "t2_target_weight": round(t2_target, 4),
        "last_change_date": last_change_date.strftime("%Y-%m-%d"),
        "score": round(score_val, 2),
        "mood_zone": zone,
        "regime": regime_str,
        "etf_close_signal_day": round(close_sig, 4),
        "etf_close_latest_day": round(close_latest, 4),
        "ma120": round(ma120_val, 4),
        "rank_turnover": round(float(cur["rank_turnover"]), 2),
        "rank_leverage": round(float(cur["rank_leverage"]), 2),
        "rank_momentum": round(float(cur["rank_momentum"]), 2),
        "switches": {
            "s3_ma120": s3,
            "s5_divergence": s5,
            "s6b_bubble": s6b,
            "s3_changed": s3 != p3,
            "s5_changed": s5 != p5,
            "s6b_changed": s6b != p6b,
        },
        "core_action_zh": core_action,
        "payday_advice_park_zh": park_tip,
        "payday_advice_no_hot60_zh": no_hot_tip,
        "bot_message_zh": bot_message,
    }


def render_chart(sig: pd.DataFrame, decision: dict, out_path: Path) -> Path:
    """渲染深色专业风格 510500 H5_tri 每日信号与仓位看板 PNG。"""
    plt.rcParams["font.sans-serif"] = [
        "Microsoft YaHei", "Noto Sans CJK SC", "WenQuanYi Micro Hei", "SimHei", "DejaVu Sans",
    ]
    plt.rcParams["axes.unicode_minus"] = False

    valid = sig.dropna(subset=["h5_tri"])
    view = valid.iloc[-250:].copy()  # 近一年约 250 交易日

    bg = "#0f1419"
    panel_bg = "#151c24"
    grid_c = "#263241"
    text_c = "#e6edf3"
    muted_c = "#8b949e"

    fig = plt.figure(figsize=(14, 9.2), facecolor=bg)
    gs = fig.add_gridspec(4, 1, height_ratios=[1.25, 3.4, 2.0, 1.05], hspace=0.20)

    # 0. 顶部实盘决策卡片
    ax0 = fig.add_subplot(gs[0])
    ax0.set_facecolor(bg)
    ax0.axis("off")

    act = decision["action_type"]
    if act == "BUY_UP":
        badge_bg, badge_edge, badge_txt = "#123524", "#2ecc71", f"▲ 触发变档加仓  {decision['prev_target_weight']:.1%} → {decision['target_weight']:.1%}"
    elif act == "SELL_DOWN":
        badge_bg, badge_edge, badge_txt = "#3b171b", "#e74c3c", f"▼ 触发变档减仓  {decision['prev_target_weight']:.1%} → {decision['target_weight']:.1%}"
    else:
        badge_bg, badge_edge, badge_txt = "#1c2633", "#58a6ff", f"● 维持原档不动  目标仓位 {decision['target_weight']:.1%}"

    box = FancyBboxPatch((0.0, 0.05), 1.0, 0.90, boxstyle="round,pad=0.02,rounding_size=0.02",
                         facecolor=badge_bg, edgecolor=badge_edge, linewidth=2.0, transform=ax0.transAxes)
    ax0.add_patch(box)

    ax0.text(0.02, 0.72, f"510500 中证500ETF · H5_tri 三核实盘信号看板",
             color=text_c, fontsize=14.5, fontweight="bold", transform=ax0.transAxes, va="center")
    ax0.text(0.98, 0.72, badge_txt, color=badge_edge, fontsize=14, fontweight="bold",
             transform=ax0.transAxes, va="center", ha="right")

    sw = decision["switches"]
    sw_line = (
        f"信号日: {decision['signal_date']}"
        + (f"（{decision['latest_price_date']}融资未出暂沿用）" if decision["margin_pending"] else "（数据完整）")
        + f"  |  三开关: [3-MA120]={'开' if sw['s3_ma120'] else '关'} · "
        + f"[5-背离]={'开' if sw['s5_divergence'] else '关'} · "
        + f"[6B-逃顶]={'开' if sw['s6b_bubble'] else '关'}  |  "
        + f"T+2核对: {decision['t2_target_weight']:.1%}  |  上次变档: {decision['last_change_date']}"
    )
    ax0.text(0.02, 0.42, sw_line, color="#c9d1d9", fontsize=10.2, transform=ax0.transAxes, va="center")
    ax0.text(0.02, 0.16, f"操作指令: {decision['core_action_zh']}",
             color="#ffd166" if decision["action_required"] else "#9ecbff",
             fontsize=10.3, fontweight="bold", transform=ax0.transAxes, va="center")

    # 1. 主图：510500 后复权走势 + MA120 + 目标仓位底色 + 变档买卖点箭头
    ax1 = fig.add_subplot(gs[1])
    ax1.set_facecolor(panel_bg)
    dates = view.index
    y_min, y_max = float(view[["etf_close", "ma120"]].min().min()), float(view[["etf_close", "ma120"]].max().max())
    pad = (y_max - y_min) * 0.10
    ax1.set_ylim(y_min - pad, y_max + pad)

    # 按 H5_tri 目标档位涂淡底色
    gear_colors = {0.0: "#e74c3c", 1.0 / 3.0: "#f39c12", 2.0 / 3.0: "#3498db", 1.0: "#2ecc71"}
    w_arr = view["h5_tri"].to_numpy()
    start_i = 0
    for i in range(1, len(dates) + 1):
        if i == len(dates) or abs(w_arr[i] - w_arr[start_i]) > TOL:
            lvl = round(w_arr[start_i] * 3) / 3.0
            ax1.axvspan(dates[start_i], dates[i - 1], color=gear_colors.get(lvl, "#555555"), alpha=0.09, lw=0)
            start_i = i

    ax1.plot(dates, view["etf_close"], color="#f0f6fc", lw=2.0, label="510500 后复权收盘")
    ax1.plot(dates, view["ma120"], color="#f1c40f", lw=1.4, ls="--", alpha=0.9, label="MA120 牛熊分界")

    # 标注近一年所有变档买卖点
    diffs = view["h5_tri"].diff()
    up_pts = view[diffs > TOL]
    dn_pts = view[diffs < -TOL]
    if len(up_pts):
        ax1.scatter(up_pts.index, up_pts["etf_close"], marker="^", s=85, color="#2ecc71",
                    edgecolors="white", linewidths=0.7, zorder=5, label="变档加仓信号")
        for dt, row in up_pts.iterrows():
            ax1.annotate(f"{row['h5_tri']:.0%}", (dt, row["etf_close"]), xytext=(0, 8),
                         textcoords="offset points", ha="center", fontsize=8, color="#2ecc71", fontweight="bold")
    if len(dn_pts):
        ax1.scatter(dn_pts.index, dn_pts["etf_close"], marker="v", s=85, color="#ff6b6b",
                    edgecolors="white", linewidths=0.7, zorder=5, label="变档减仓信号")
        for dt, row in dn_pts.iterrows():
            ax1.annotate(f"{row['h5_tri']:.0%}", (dt, row["etf_close"]), xytext=(0, -13),
                         textcoords="offset points", ha="center", fontsize=8, color="#ff6b6b", fontweight="bold")

    ax1.set_ylabel("510500 后复权价", color=text_c, fontsize=10)
    ax1.set_title("510500 近一年走势、MA120 与 H5_tri 变档点位（底色：红0% / 橙33% / 蓝67% / 绿100%）",
                  color=text_c, fontsize=11, loc="left", pad=6)
    ax1.grid(True, color=grid_c, alpha=0.6, lw=0.7)
    ax1.tick_params(colors=muted_c, labelbottom=False)
    ax1.legend(loc="upper left", facecolor=panel_bg, edgecolor=grid_c, labelcolor=text_c, fontsize=8.8, ncol=4)

    # 2. 中图：三因子纯净情绪分
    ax2 = fig.add_subplot(gs[2], sharex=ax1)
    ax2.set_facecolor(panel_bg)
    ax2.axhspan(0, 20, color="#3498db", alpha=0.14)
    ax2.axhspan(80, 100, color="#e74c3c", alpha=0.14)
    ax2.axhline(20, color="#5dade2", lw=0.9, ls="--", alpha=0.7)
    ax2.axhline(60, color="#8b949e", lw=0.8, ls=":", alpha=0.6)
    ax2.axhline(80, color="#ff6b6b", lw=0.9, ls="--", alpha=0.7)
    ax2.plot(dates, view["score"], color="#58a6ff", lw=1.9, label="三因子平滑情绪分 (score)")
    ax2.scatter([dates[-1]], [view["score"].iloc[-1]], color="#ffd166", s=55, zorder=5)
    ax2.set_ylim(0, 100)
    ax2.set_ylabel("情绪分 (0-100)", color=text_c, fontsize=10)
    ax2.set_title(
        f"三因子市场情绪：{decision['score']:.2f}（{decision['mood_zone']}）｜"
        f"成交分位 {decision['rank_turnover']:.1f} · 融资分位 {decision['rank_leverage']:.1f} · 动量分位 {decision['rank_momentum']:.1f}",
        color=text_c, fontsize=10.5, loc="left", pad=5,
    )
    ax2.grid(True, color=grid_c, alpha=0.6, lw=0.7)
    ax2.tick_params(colors=muted_c, labelbottom=False)

    # 3. 底图：H5_tri 目标仓位阶梯图
    ax3 = fig.add_subplot(gs[3], sharex=ax1)
    ax3.set_facecolor(panel_bg)
    ax3.step(dates, view["h5_tri"] * 100.0, where="post", color="#2ecc71", lw=2.0)
    ax3.fill_between(dates, 0, view["h5_tri"] * 100.0, step="post", color="#2ecc71", alpha=0.22)
    ax3.set_yticks([0, 33.3, 66.7, 100])
    ax3.set_yticklabels(["0%", "33%", "67%", "100%"])
    ax3.set_ylim(-5, 110)
    ax3.set_ylabel("目标仓位", color=text_c, fontsize=9.5)
    ax3.grid(True, color=grid_c, alpha=0.6, lw=0.7)
    ax3.tick_params(colors=muted_c)
    ax3.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
    ax3.xaxis.set_major_locator(mdates.MonthLocator(interval=2))

    fig.text(
        0.01, 0.008,
        f"生成时间(北京): {datetime.now(TZ_BJ).strftime('%Y-%m-%d %H:%M')}  |  "
        f"月度定投提示: 模式A(H5_park)新钱先存货基等变档调仓 · 模式B(H5_no_hot60)情绪≥60缓买",
        color=muted_c, fontsize=8.5,
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(out_path.name + ".tmp.png")
    fig.savefig(tmp, dpi=170, bbox_inches="tight", facecolor=bg)
    plt.close(fig)
    if out_path.exists():
        out_path.unlink()
    tmp.replace(out_path)
    return out_path


def run_pipeline(offline: bool, work_dir: Path, out_dir: Path) -> tuple[list[Path], dict, dict, bool, dict]:
    """供 macro-charts-hub/run_all.py 调用的标准模块入口。"""
    work_dir.mkdir(parents=True, exist_ok=True)
    cache_path = work_dir / "daily.csv.gz"
    if not cache_path.exists():
        if not SEED_PATH.exists():
            raise FileNotFoundError(f"缺少离线种子底表: {SEED_PATH}")
        df = pd.read_csv(SEED_PATH, index_col="date", parse_dates=["date"])
        df.to_csv(cache_path, index=True, date_format="%Y-%m-%d", compression={"method": "gzip", "mtime": 0})
    else:
        df = pd.read_csv(cache_path, index_col="date", parse_dates=["date"])

    degraded = False
    net_detail = {"failed_sources": []}
    if not offline:
        updated, net_detail = fetch_online_updates(df)
        degraded = bool(net_detail["failed_sources"])
        # 仅在有效更新后原子写回缓存
        tmp_csv = cache_path.with_name(cache_path.name + ".tmp")
        updated.to_csv(tmp_csv, index=True, date_format="%Y-%m-%d", compression={"method": "gzip", "mtime": 0})
        if cache_path.exists():
            cache_path.unlink()
        tmp_csv.replace(cache_path)
        df = updated

    sig = compute_h5_tri(df)
    verify_reference_day(sig)
    decision = build_decision_payload(sig, df)

    png_path = render_chart(sig, decision, work_dir / "csi500_h5_signal.png")
    dates = {
        "signal_date": decision["signal_date"],
        "latest_price_date": decision["latest_price_date"],
        "last_change_date": decision["last_change_date"],
    }
    readings = {
        "target_weight": decision["target_weight"],
        "prev_target_weight": decision["prev_target_weight"],
        "t2_target_weight": decision["t2_target_weight"],
        "score": decision["score"],
        "etf_close": decision["etf_close_signal_day"],
        "ma120": decision["ma120"],
        "s3_ma120": decision["switches"]["s3_ma120"],
        "s5_divergence": decision["switches"]["s5_divergence"],
        "s6b_bubble": decision["switches"]["s6b_bubble"],
    }
    detail = {**decision, **net_detail}
    return [png_path], dates, readings, degraded, detail


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="单独运行 510500 H5_tri 每日信号出图")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--out", type=Path, default=MODULE_DIR.parent / "outputs" / "latest")
    args = parser.parse_args()
    work = MODULE_DIR.parent / ".runtime" / "csi500_h5"
    imgs, dates, readings, degraded, detail = run_pipeline(args.offline, work, args.out)
    print(detail["bot_message_zh"])
    print("PNG:", imgs[0])
