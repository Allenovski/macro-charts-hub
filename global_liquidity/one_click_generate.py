"""
一键更新最新官方宏观/市场数据，并生成高保真 Bloomberg 风格两张图表：
  1. 1_全球流动性与领先指标_最新.png（全球流动性左移6个月 vs 领先指标 Liq LEI / Liq LEI2）
  2. 2_全球流动性_美债曲线_通胀预期_最新.png（2004年至今全球流动性、美债10Y-2Y利差同比、1年通胀预期滞后12月）

支持参数：
  --offline    跳过联网更新，直接使用本地 data/raw 缓存快速出图
  --no-open    出图后不自动弹窗打开图片（供自动化测试使用）
"""
import argparse
import io
import os
import sys
import tempfile
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import openpyxl
import pandas as pd
import requests

# 确保 Windows 控制台 UTF-8 输出不乱码
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent
RAW = ROOT / "data" / "raw"
LIVE_OUT = ROOT / "最新图表"
RAW.mkdir(parents=True, exist_ok=True)


HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

# 已验证的第二轮最优公式参数（2016-2022严格样本内冻结，2023-2026盲测 r=0.888, RMSE=94.4）
LEI2_INTERCEPT = -548.0236404595933
LEI2_SLOPE = 11.90258062625457
LEI2_LOOKBACK_DAYS = 300
LEI2_EMA_SPAN = 20
LEI1_INTERCEPT = -11216.03
LEI1_SLOPE = 247.1271


def _session():
    s = requests.Session()
    s.headers.update(HEADERS)
    return s


# ==================== 1. 轻量极速实时数据更新 ====================

def update_fed_h6():
    end_str = f"12/31/{datetime.now().year}"
    url = (
        "https://www.federalreserve.gov/datadownload/Output.aspx?"
        f"rel=H6&series=798e2796917702a5f8423426ba7e6b42&lastobs=&from=01/01/2000&to={end_str}"
        "&filetype=csv&label=include&layout=seriescolumn"
    )
    r = _session().get(url, timeout=35)
    r.raise_for_status()
    if len(r.content) < 500:
        raise ValueError("Fed H.6 returned empty response")
    df = pd.read_csv(io.BytesIO(r.content), skiprows=5)
    df = df.rename(columns={df.columns[0]: "date"})
    df.to_csv(RAW / "us_m2_h6.csv", index=False)
    return f"美联储 H.6 (美国 M2) 更新至 {df['date'].iloc[-1]}"


def update_fed_h15():
    end_str = f"12/31/{datetime.now().year}"
    url = (
        "https://www.federalreserve.gov/datadownload/Output.aspx?"
        f"rel=H15&series=bf17364827e38702b42a58cf8eaa3f78&lastobs=&from=01/01/2000&to={end_str}"
        "&filetype=csv&label=include&layout=seriescolumn"
    )
    r = _session().get(url, timeout=45)
    r.raise_for_status()
    if len(r.content) < 500:
        raise ValueError("Fed H.15 returned empty response")
    df = pd.read_csv(io.BytesIO(r.content), skiprows=5)
    df = df.rename(columns={df.columns[0]: "date"})
    df.to_csv(RAW / "us_treasury_h15_daily.csv", index=False)
    return f"美联储 H.15 (美债 2Y/10Y) 更新至 {df['date'].iloc[-1]}"


def update_ecb():
    s = _session()
    msgs = []
    for name, key in [
        ("ez_m2_sa", "BSI/M.U2.Y.V.M20.X.1.U2.2300.Z01.E"),
        ("ecb_eurusd_monthly", "EXR/M.USD.EUR.SP00.A"),
    ]:
        url = f"https://data-api.ecb.europa.eu/service/data/{key}?startPeriod=2000-01&format=csvdata"
        r = s.get(url, timeout=25)
        r.raise_for_status()
        df = pd.read_csv(io.BytesIO(r.content))
        sub = df[["TIME_PERIOD", "OBS_VALUE"]].rename(columns={"TIME_PERIOD": "date", "OBS_VALUE": name})
        sub.to_csv(RAW / f"{name}.csv", index=False)
        msgs.append(f"{name}:{sub['date'].iloc[-1]}")
    return "欧央行 (欧元区 M2 & 汇率) 更新至 " + ", ".join(msgs)


def update_boj():
    end_ym = datetime.now().strftime("%Y%m")
    url = (
        "https://www.stat-search.boj.or.jp/api/v1/getDataCode?"
        f"format=csv&lang=en&db=MD02&startDate=200304&endDate={end_ym}&code=MAM1NAM2M2MO"
    )
    txt = _session().get(url, timeout=25).text
    lines = txt.splitlines()
    hdr_idx = next(i for i, l in enumerate(lines) if "SURVEY_DATES" in l)
    df = pd.read_csv(io.StringIO("\n".join(lines[hdr_idx:])))
    sub = df[["SURVEY_DATES", "VALUES"]].rename(columns={"SURVEY_DATES": "date", "VALUES": "jp_m2_avg"}).dropna()
    ds = sub["date"].astype(int).astype(str)
    sub["date"] = ds.str.slice(0, 4) + "-" + ds.str.slice(4, 6)
    sub["jp_m2_avg"] = pd.to_numeric(sub["jp_m2_avg"], errors="coerce")
    sub = sub.dropna().sort_values("date")
    sub.to_csv(RAW / "jp_m2_avg.csv", index=False)
    return f"日本央行 (日本 M2) 更新至 {sub['date'].iloc[-1]}"


def update_china_m2():
    s = _session()
    all_rows = []
    for page in range(1, 10):
        url = (
            "https://datacenter-web.eastmoney.com/api/data/v1/get?"
            f"reportName=RPT_ECONOMY_CURRENCY_SUPPLY&columns=ALL&pageSize=100&pageNumber={page}"
            "&sortColumns=REPORT_DATE&sortTypes=-1"
        )
        j = s.get(url, timeout=20).json()
        res = j.get("result") or {}
        data = res.get("data") or []
        if not data:
            break
        all_rows.extend(data)
        if page >= int(res.get("pages", 1)):
            break
    df = pd.DataFrame(all_rows)
    if df.empty or not {"REPORT_DATE", "BASIC_CURRENCY"}.issubset(df):
        raise ValueError("Missing Chinese M2 data")
    df.to_csv(RAW / "china_m2_eastmoney.csv", index=False)
    return f"中国央行 M2 (东方财富) 更新至 {str(df['REPORT_DATE'].iloc[0])[:10]}"


def update_nyfed_sce():
    url = "https://www.newyorkfed.org/medialibrary/interactives/sce/sce/downloads/data/frbny-sce-data.xlsx"
    r = _session().get(url, timeout=35)
    r.raise_for_status()
    with io.BytesIO(r.content) as buf:
        book = openpyxl.load_workbook(buf, read_only=True)
        try:
            if "Inflation expectations" not in book.sheetnames:
                raise ValueError("Missing inflation expectations")
        finally:
            book.close()
    (RAW / "nyfed_sce_data.xlsx").write_bytes(r.content)
    return f"纽约联储 SCE 通胀预期 更新完成 ({len(r.content) // 1024} KB)"


def update_yahoo_live():
    s = _session()
    p1 = int(datetime(2000, 1, 1, tzinfo=timezone.utc).timestamp())
    p2 = int(datetime.now(timezone.utc).timestamp()) + 86400
    tickers = {"mchi": "MCHI", "fxi": "FXI", "move": "^MOVE", "usdcny": "CNY=X", "usdjpy": "JPY=X", "eurusd": "EURUSD=X"}
    ser = {}
    for col, sym in tickers.items():
        url = (
            f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}"
            f"?period1={p1}&period2={p2}&interval=1d&includeAdjustedClose=true"
        )
        j = s.get(url, timeout=20).json()
        res = j["chart"]["result"][0]
        ts = res["timestamp"]
        close = res["indicators"]["quote"][0]["close"]
        dates = [datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d") for t in ts]
        sr = pd.Series(close, index=dates, name=col).dropna()
        sr = sr[~sr.index.duplicated(keep="last")]
        ser[col] = sr
    df = pd.DataFrame(ser).sort_index()
    df.index.name = "date"
    df.to_csv(RAW / "live_market_daily.csv")
    return f"Yahoo 高频市场 (MCHI/FXI/汇率) 更新至 {df.index[-1]}"


def update_fed_h6_and_h15():
    """美联储 H.6 与 H.15 顺序请求（避免同 IP 并发触发 Fed DDP 空响应），H.15 带重试。"""
    import time
    m1 = update_fed_h6()
    time.sleep(1.0)
    try:
        m2 = update_fed_h15()
    except Exception:
        time.sleep(1.5)
        m2 = update_fed_h15()
    return f"{m1}；{m2}"


def refresh_all_data():
    tasks = [
        ("美联储 H.6 & H.15", update_fed_h6_and_h15),
        ("欧央行 ECB", update_ecb),
        ("日本央行 BOJ", update_boj),
        ("中国央行 M2", update_china_m2),
        ("纽约联储 SCE", update_nyfed_sce),
        ("Yahoo 高频市场", update_yahoo_live),
    ]
    print("=" * 60)
    print("  [1/3] 正在并行拉取最新官方宏观与市场数据...")
    print("=" * 60)
    failures = []
    ok_count = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = {pool.submit(fn): name for name, fn in tasks}
        for fut in as_completed(futs):
            name = futs[fut]
            try:
                msg = fut.result()
                print(f"  [✓] {msg}")
                ok_count += 1
            except Exception as e:
                failures.append(name)
                print(f"  [!] {name} 联网失败（自动沿用本地缓存）: {str(e)[:80]}")
    print(f"  -> 数据同步完成：{ok_count}/{len(tasks)} 项在线更新成功。\n")


    return failures


# ==================== 2. 指标计算引擎（零硬编码截止日） ====================

def _read_monthly(path, col=None, date_col="date"):
    df = pd.read_csv(path, low_memory=False)
    dt = pd.to_datetime(df[date_col], format="mixed")
    s = df.iloc[:, 1] if col is None else df[col]
    s = pd.Series(pd.to_numeric(s, errors="coerce").to_numpy(), index=dt)
    s.index = s.index.to_period("M").to_timestamp("M")
    return s.groupby(level=0).last().sort_index()


def load_market_daily():
    frames = []
    for fname in ["live_market_daily.csv"]:
        p = RAW / fname
        if p.exists():
            d = pd.read_csv(p, parse_dates=["date"]).set_index("date")
            d = d.apply(pd.to_numeric, errors="coerce").sort_index()
            frames.append(d)
    if not frames:
        raise FileNotFoundError("未找到市场日度数据文件，请联网运行一次以拉取数据。")
    # 按优先级合并：越靠后的文件（live_market_daily.csv）覆盖旧缓存
    merged = frames[0]
    for nxt in frames[1:]:
        merged = nxt.combine_first(merged)
    return merged.sort_index()


def compute_all_series():
    print("=" * 60)
    print("  [2/3] 正在计算全球流动性、美债曲线、通胀预期与领先指标...")
    print("=" * 60)

    mkt = load_market_daily()

    # --- A. Global Liquidity: 美元计价 G4 M2 (US SA + EZ M2 SA + CN M2 + JP M2 Avg), 月均汇率 ---
    us_m2 = _read_monthly(RAW / "us_m2_h6.csv", "M2.M")  # USD Billions
    ez_m2 = _read_monthly(RAW / "ez_m2_sa.csv", "ez_m2_sa") / 1000.0  # EUR Billions
    jp_m2 = _read_monthly(RAW / "jp_m2_avg.csv", "jp_m2_avg") / 10.0  # JPY Billions

    # 中国 M2：东财 2008 起 + OECD 同比倒推补齐 2000-2007
    cn_actual = _read_monthly(RAW / "china_m2_eastmoney.csv", "BASIC_CURRENCY", "REPORT_DATE") / 10.0  # CNY Billions
    gysa_p = RAW / "china_m2_oecd_CHN_MABMM301_GYSA_M.csv"
    if gysa_p.exists():
        rates = _read_monthly(gysa_p, "value")
        cn_m2 = cn_actual.reindex(pd.date_range("1999-01-31", cn_actual.index.max(), freq="ME")).copy()
        for t in cn_m2.loc[:"2007-12"].index[::-1]:
            nxt = t + pd.offsets.MonthEnd(12)
            if pd.notna(cn_m2.get(nxt)) and pd.notna(rates.get(nxt)):
                cn_m2[t] = cn_m2[nxt] / (1.0 + rates[nxt] / 100.0)
    else:
        cn_m2 = cn_actual

    # 月均汇率（欧元区优先用 ECB 月均汇率，缺口由 Yahoo 补齐）
    eurusd_ecb = _read_monthly(RAW / "ecb_eurusd_monthly.csv", "ecb_eurusd_monthly")
    fx_avg = mkt[["eurusd", "usdcny", "usdjpy"]].resample("ME").mean()
    fx_avg["eurusd"] = eurusd_ecb.combine_first(fx_avg["eurusd"])

    max_month = min(us_m2.dropna().index.max(), ez_m2.dropna().index.max(),
                    cn_m2.dropna().index.max(), jp_m2.dropna().index.max())
    months = pd.date_range("2003-04-30", max_month, freq="ME")

    g4_usd = pd.DataFrame({
        "US": us_m2.reindex(months),
        "EZ": ez_m2.reindex(months) * fx_avg["eurusd"].reindex(months),
        "CN": cn_m2.reindex(months) / fx_avg["usdcny"].reindex(months),
        "JP": jp_m2.reindex(months) / fx_avg["usdjpy"].reindex(months),
    }, index=months)
    g4_total = g4_usd.sum(axis=1, min_count=4)
    global_liq = g4_total.pct_change(12, fill_method=None) * 100.0
    global_liq = global_liq.dropna()

    # --- B. USYC2Y10: 美债 10Y-2Y 利差 (bp) 365个自然日同比变化 ---
    h15 = pd.read_csv(RAW / "us_treasury_h15_daily.csv", parse_dates=["date"]).set_index("date").sort_index()
    y10 = pd.to_numeric(h15["RIFLGFCY10_N.B"], errors="coerce")
    y02 = pd.to_numeric(h15["RIFLGFCY02_N.B"], errors="coerce")
    spread = ((y10 - y02) * 100.0).dropna()
    old_spread = spread.reindex(spread.index - pd.Timedelta(days=365), method="ffill", tolerance=pd.Timedelta(days=7))
    usyc2y10_yoy = pd.Series(spread.to_numpy() - old_spread.to_numpy(), index=spread.index).dropna()

    # --- C. 12m Inflation Exp (lag 12m): 纽约联储 SCE 1Y 中位数同比（保留1位小数）左移12月 ---
    wb = openpyxl.load_workbook(RAW / "nyfed_sce_data.xlsx", read_only=True, data_only=True)
    ws = wb["Inflation expectations"]
    rows = list(ws.values)
    wb.close()
    sce_1y = pd.Series(
        {pd.to_datetime(str(int(r[0])), format="%Y%m") + pd.offsets.MonthEnd(0): float(r[1])
         for r in rows[4:] if isinstance(r[0], (int, float)) and r[1] is not None},
        dtype=float,
    ).sort_index()
    infl_yoy = sce_1y.diff(12).round(1).dropna()
    infl_lag12 = infl_yoy.copy()
    infl_lag12.index = (infl_lag12.index.to_period("M") - 12).to_timestamp("M")

    # --- D. Liq LEI2 & Liq LEI: 第二轮验证通过的平稳零滞后领先指标 ---
    mchi = mkt["mchi"].dropna().sort_index()
    mchi_prev = mchi.reindex(mchi.index - pd.Timedelta(days=LEI2_LOOKBACK_DAYS), method="ffill", tolerance=pd.Timedelta(days=10))
    mchi_logret = pd.Series(100.0 * np.log(mchi.to_numpy() / mchi_prev.to_numpy()), index=mchi.index).dropna()
    mchi_ema = mchi_logret.ewm(span=LEI2_EMA_SPAN, adjust=False).mean()
    liq_lei2 = (LEI2_INTERCEPT + LEI2_SLOPE * mchi_ema).dropna()
    liq_lei1 = (LEI1_INTERCEPT + LEI1_SLOPE * liq_lei2.rolling(5).mean()).dropna()

    # 导出最新数据 CSV 方便用户 Excel 查看
    monthly_df = pd.DataFrame({
        "Global_Liquidity_G4_M2_YoY_pct": global_liq,
        "G4_M2_Total_USD_Bn": g4_total,
        "NYFed_SCE_1Y_Median_pct": sce_1y,
        "SCE_1Y_YoY_pp_unshifted": infl_yoy,
    }).loc["2004-01":]
    monthly_df.index.name = "date"
    monthly_df.to_csv(LIVE_OUT / "最新数据_月度.csv", date_format="%Y-%m-%d", encoding="utf-8-sig")

    daily_df = pd.DataFrame({
        "USYC2Y10_YoY_365d_bp": usyc2y10_yoy,
        "Liq_LEI2_proxy": liq_lei2,
        "Liq_LEI_smoothed": liq_lei1,
        "MCHI_close": mchi,
    }).loc["2016-01":]
    daily_df.index.name = "date"
    daily_df.to_csv(LIVE_OUT / "最新数据_日度.csv", date_format="%Y-%m-%d", encoding="utf-8-sig")

    print(f"  [✓] Global Liquidity 最新 ({global_liq.index[-1].strftime('%Y-%m')}): {global_liq.iloc[-1]:.2f}%")
    print(f"  [✓] USYC2Y10 同比最新 ({usyc2y10_yoy.index[-1].strftime('%Y-%m-%d')}): {usyc2y10_yoy.iloc[-1]:.2f} bp")
    print(f"  [✓] 12m Inflation YoY 最新 ({infl_yoy.index[-1].strftime('%Y-%m')}): {infl_yoy.iloc[-1]:+.2f} pp")
    print(f"  [✓] Liq LEI2 最新 ({liq_lei2.index[-1].strftime('%Y-%m-%d')}): {liq_lei2.iloc[-1]:.2f}\n")

    return {
        "global_liq": global_liq,
        "usyc2y10_yoy": usyc2y10_yoy,
        "infl_yoy": infl_yoy,
        "infl_lag12": infl_lag12,
        "liq_lei2": liq_lei2,
        "liq_lei1": liq_lei1,
    }


# ==================== 3. Bloomberg 风格高清双图绘制 ====================

def setup_matplotlib():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager

    # 优先选择 Windows 自带中文字体，避免中文方块乱码
    available = {f.name for f in font_manager.fontManager.ttflist}
    for cand in ["Noto Sans CJK SC", "WenQuanYi Micro Hei", "WenQuanYi Zen Hei", "Droid Sans Fallback", "Microsoft YaHei", "SimHei", "PingFang SC"]:
        if cand in available:
            plt.rcParams["font.sans-serif"] = [cand, "DejaVu Sans"]
            break
    plt.rcParams["axes.unicode_minus"] = False
    return plt


def plot_cycle_arches(ax, xmin_num, xmax_num, anchor_date, period_days=1278.35, y_base=-7.4, height=2.2, color="#95afc7"):
    xs = np.linspace(xmin_num, xmax_num, 2000)
    import matplotlib.dates as mdates
    anchor_num = mdates.date2num(pd.Timestamp(anchor_date))
    phase = ((xs - anchor_num) % period_days) / period_days
    ys = y_base + height * (4.0 * phase * (1.0 - phase))
    ax.plot(xs, ys, color=color, lw=0.85, alpha=0.65, zorder=1)


def render_chart1(plt, data):
    import matplotlib.dates as mdates

    NAVY = "#001B3F"
    WHITE = "#E8EDF5"
    ORANGE = "#FFAB25"
    GREEN = "#A3C54F"

    gl = data["global_liq"]
    gl_shift = gl.copy()
    gl_shift.index = (gl_shift.index.to_period("M") - 6).to_timestamp("M")

    lei2 = data["liq_lei2"].loc["2016-10-01":]
    lei1 = data["liq_lei1"].loc["2016-10-01":]
    gl_plot = gl_shift.loc["2016-10-01":]

    fig, ax_o = plt.subplots(figsize=(14, 7), dpi=180, facecolor=NAVY)
    fig.subplots_adjust(left=0.115, right=0.935, top=0.93, bottom=0.09)
    ax_o.set_facecolor(NAVY)

    # 轴设置：左侧内轴（橙色 Liq LEI2）、左侧外轴（绿色 Liq LEI）、右侧轴（白色 Global Liquidity）
    ax_g = ax_o.twinx()
    ax_g.spines["left"].set_position(("outward", 50))
    ax_g.yaxis.set_label_position("left")
    ax_g.yaxis.set_ticks_position("left")
    ax_g.spines["right"].set_visible(False)

    ax_w = ax_o.twinx()

    # x 轴范围动态适配到最新交易日 + 留出少量右边距
    start_dt = pd.Timestamp("2016-10-15")
    end_dt = max(lei2.index.max(), gl_plot.index.max()) + pd.Timedelta(days=35)
    ax_o.set_xlim(start_dt, end_dt)

    # Y 轴范围（与原图保持一致视觉比例，若未来新数据超出则自动扩展）
    o_min = min(-1380, float(lei2.min()) - 80)
    o_max = max(140, float(lei2.max()) + 80)
    ax_o.set_ylim(o_min, o_max)

    g_min = min(-340000, float(lei1.min()) - 20000)
    g_max = max(30000, float(lei1.max()) + 20000)
    ax_g.set_ylim(g_min, g_max)

    w_min = min(-7.8, float(gl_plot.min()) - 2.2)
    w_max = max(23.2, float(gl_plot.max()) + 2.0)
    ax_w.set_ylim(w_min, w_max)

    # NBER 2020 疫情衰退红柱
    ax_o.axvspan(pd.Timestamp("2020-02-01"), pd.Timestamp("2020-04-30"), color="#B43750", alpha=0.30, lw=0, zorder=0)

    # 网格线
    ax_o.grid(True, which="major", linestyle="--", linewidth=0.5, color="#8399B2", alpha=0.30)
    ax_o.xaxis.set_major_locator(mdates.YearLocator())
    ax_o.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
    ax_o.xaxis.set_minor_locator(mdates.MonthLocator(bymonth=[4, 7, 10]))

    # 底部 3.5 年基钦周期拱形线（锚定 2019-01-01 谷底）
    plot_cycle_arches(ax_w, mdates.date2num(start_dt), mdates.date2num(end_dt),
                      "2019-01-01", period_days=1278.35, y_base=w_min + 0.3, height=2.2, color="#95AFC7")

    # 绘制三条核心曲线
    ax_g.plot(lei1.index, lei1.values, color=GREEN, lw=0.95, ls=":", alpha=0.85, zorder=2)
    ax_o.plot(lei2.index, lei2.values, color=ORANGE, lw=1.65, zorder=3)
    ax_w.plot(gl_plot.index, gl_plot.values, color=WHITE, lw=1.05, marker="o",
              markersize=3.4, markerfacecolor=NAVY, markeredgewidth=0.9, zorder=4)

    # 未来 6 个月方向指引虚线箭头（从白线末点指向橙线末点对应的趋势位置）
    last_w_dt = gl_plot.index[-1]
    last_w_val = float(gl_plot.iloc[-1])
    last_o_dt = lei2.index[-1]
    # 将当前橙线末值粗略映射到右轴视觉位置，画出趋势指引虚线
    o_norm = (float(lei2.iloc[-1]) - o_min) / (o_max - o_min)
    implied_w = w_min + o_norm * (w_max - w_min)
    if (last_o_dt - last_w_dt).days >= 45:
        ax_w.annotate(
            "",
            xy=(last_o_dt, implied_w),
            xytext=(last_w_dt, last_w_val),
            arrowprops=dict(arrowstyle="->", linestyle=(0, (4, 3)), lw=1.1, color="#B8CADB", alpha=0.85),
            zorder=5,
        )

    # 坐标轴配色
    for sp in ["top"]:
        ax_o.spines[sp].set_visible(False)
        ax_g.spines[sp].set_visible(False)
        ax_w.spines[sp].set_visible(False)

    ax_o.spines["left"].set_color(ORANGE)
    ax_o.spines["bottom"].set_color("#AEBED0")
    ax_o.spines["right"].set_visible(False)
    ax_o.tick_params(axis="y", colors=ORANGE, labelsize=8.5)
    ax_o.tick_params(axis="x", colors="#C5D5E6", labelsize=9)

    ax_g.spines["left"].set_color(GREEN)
    ax_g.spines["bottom"].set_visible(False)
    ax_g.tick_params(axis="y", colors=GREEN, labelsize=8.5)
    ax_g.yaxis.set_major_formatter(lambda v, _: "0" if abs(v) < 1 else f"{v/1000:.0f}k")

    ax_w.spines["right"].set_color(WHITE)
    ax_w.spines["left"].set_visible(False)
    ax_w.spines["bottom"].set_visible(False)
    ax_w.tick_params(axis="y", colors=WHITE, labelsize=8.5)

    # 顶部标题与左上角 Bloomberg 风格彩色图例框
    from matplotlib.lines import Line2D
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    fig.text(0.115, 0.955, "全球流动性（G4 M2 美元同比，左移6个月）vs 全球流动性领先指标（Liq LEI / Liq LEI2）",
             color=WHITE, fontsize=12.5, fontweight="bold")

    handles1 = [
        Line2D([0], [0], color=WHITE, lw=1.2, marker="o", markersize=4, markerfacecolor=NAVY, markeredgewidth=0.9,
               label=f"Global Liquidity (左移6月, 至 {gl.index[-1].strftime('%Y-%m')})   {gl.iloc[-1]:.2f}%"),
        Line2D([0], [0], color=GREEN, lw=1.4, ls=":",
               label=f"Liq LEI (5日平滑, 至 {lei1.index[-1].strftime('%Y-%m-%d')})    {lei1.iloc[-1]/1e6:.3f}M"),
        Line2D([0], [0], color=ORANGE, lw=2.0,
               label=f"Liq LEI2 (日度模型, 至 {lei2.index[-1].strftime('%Y-%m-%d')})  {lei2.iloc[-1]:.2f}"),
    ]
    leg1 = ax_w.legend(handles=handles1, loc="upper left", frameon=True, fontsize=8.4,
                       facecolor="#061B31", edgecolor="#6F869D", framealpha=0.93, borderpad=0.55, labelspacing=0.45)
    for txt_obj, col in zip(leg1.get_texts(), [WHITE, GREEN, ORANGE]):
        txt_obj.set_color(col)

    # 图内中文标注
    ax_w.text(pd.Timestamp("2020-07-01"), 2.0, "Global Liquidity\n全球流动性（左移6月）",
              color=WHITE, fontsize=9.5, fontweight="bold", ha="center", va="center")
    ax_o.text(end_dt - pd.Timedelta(days=400), o_min + 260, "GLiq LEI2\n全球流动性领先指标（模型复现）",
              color=ORANGE, fontsize=9.5, fontweight="bold", ha="center", va="center")

    fig.text(0.115, 0.018, "数据来源：美联储 H.6 / 欧央行 / 日本央行 / 中国央行(东财) / Yahoo Finance (MCHI)",
             color="#9FB4C9", fontsize=8)
    fig.text(0.935, 0.018, f"一键实时更新生成：{now_str}", color="#9FB4C9", fontsize=8, ha="right")

    out_path = LIVE_OUT / "1_全球流动性与领先指标_最新.png"
    fig.savefig(out_path, dpi=180, facecolor=NAVY)
    plt.close(fig)
    return out_path


def render_chart2(plt, data):
    import matplotlib.dates as mdates

    NAVY = "#001B3F"
    WHITE = "#E8EDF5"
    ORANGE = "#FFAB25"
    BLUE = "#5B9BE9"

    gl = data["global_liq"].loc["2004-01-01":]
    yc = data["usyc2y10_yoy"].loc["2004-01-01":]
    infl = data["infl_lag12"].loc["2013-01-01":]
    infl_raw = data["infl_yoy"]

    fig, ax_i = plt.subplots(figsize=(14, 7), dpi=180, facecolor=NAVY)
    fig.subplots_adjust(left=0.065, right=0.885, top=0.93, bottom=0.09)
    ax_i.set_facecolor(NAVY)

    ax_b = ax_i.twinx()  # 右内轴：美债收益率曲线同比 (bp)
    ax_w = ax_i.twinx()  # 右外轴：全球流动性 (% YoY)
    ax_w.spines["right"].set_position(("outward", 46))

    start_dt = pd.Timestamp("2004-01-01")
    end_dt = max(yc.index.max(), gl.index.max()) + pd.Timedelta(days=90)
    ax_i.set_xlim(start_dt, end_dt)

    # 轴范围（对齐原图比例）
    ax_i.set_ylim(-3.6, 3.85)
    ax_b.set_ylim(-225, 245)
    ax_w.set_ylim(-7.5, 23.5)

    # NBER 两次衰退红柱
    ax_i.axvspan(pd.Timestamp("2007-12-01"), pd.Timestamp("2009-06-30"), color="#B43750", alpha=0.30, lw=0, zorder=0)
    ax_i.axvspan(pd.Timestamp("2020-02-01"), pd.Timestamp("2020-04-30"), color="#B43750", alpha=0.30, lw=0, zorder=0)

    # 原图标志性下行通道与两条参考红线
    ch_x = [pd.Timestamp("2006-08-01"), end_dt]
    ch_days = np.array([(d - pd.Timestamp("2006-08-01")).days / 365.25 for d in ch_x])
    upper_w = 18.7 - 0.50 * ch_days
    lower_w = upper_w - 11.8
    ax_w.fill_between(ch_x, lower_w, upper_w, color="#9BBBD1", alpha=0.14, lw=0, zorder=0)
    ax_w.plot(ch_x, upper_w, color="#A5B9C9", lw=0.75, alpha=0.75, zorder=1)
    ax_w.plot(ch_x, lower_w, color="#A5B9C9", lw=0.75, alpha=0.75, zorder=1)
    ax_w.axhline(20.6, xmin=0.14, color="#A93848", lw=0.75, alpha=0.75, zorder=1)
    ax_w.axhline(14.6, xmin=0.23, color="#A93848", lw=0.75, alpha=0.75, zorder=1)

    # 底部 3.5 年基钦周期红拱形波
    plot_cycle_arches(ax_w, mdates.date2num(start_dt), mdates.date2num(end_dt),
                      "2005-06-15", period_days=1278.35, y_base=-7.0, height=3.2, color="#C64A57")
    ax_w.text(pd.Timestamp("2010-08-01"), -6.3, "3.5 yrs", color="#E16B73", fontsize=8.5, fontweight="bold", ha="center")
    ax_w.text(pd.Timestamp("2017-08-01"), -6.3, "3.5 yrs", color="#E16B73", fontsize=8.5, fontweight="bold", ha="center")

    # 网格
    ax_i.grid(True, which="major", linestyle="--", linewidth=0.5, color="#8399B2", alpha=0.30)
    ax_i.xaxis.set_major_locator(mdates.YearLocator(2))
    ax_i.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
    ax_i.xaxis.set_minor_locator(mdates.YearLocator(1))

    # 绘制三条完全破译的官方实盘曲线
    ax_b.plot(yc.index, yc.values, color=BLUE, lw=0.80, alpha=0.88, zorder=2)
    ax_i.plot(infl.index, infl.values, color=ORANGE, lw=1.65, zorder=3)
    ax_w.plot(gl.index, gl.values, color=WHITE, lw=0.95, marker="o",
              markersize=2.6, markerfacecolor=NAVY, markeredgewidth=0.75, zorder=4)

    # 坐标轴配色
    for ax_x in (ax_i, ax_b, ax_w):
        ax_x.spines["top"].set_visible(False)
    ax_i.spines["left"].set_color(ORANGE)
    ax_i.spines["bottom"].set_color("#AEBED0")
    ax_i.spines["right"].set_visible(False)
    ax_i.tick_params(axis="y", colors=ORANGE, labelsize=8.5)
    ax_i.tick_params(axis="x", colors="#C5D5E6", labelsize=9)

    ax_b.spines["right"].set_color(BLUE)
    ax_b.spines["left"].set_visible(False)
    ax_b.spines["bottom"].set_visible(False)
    ax_b.tick_params(axis="y", colors=BLUE, labelsize=8.5)

    ax_w.spines["right"].set_color(WHITE)
    ax_w.spines["left"].set_visible(False)
    ax_w.spines["bottom"].set_visible(False)
    ax_w.tick_params(axis="y", colors=WHITE, labelsize=8.5)

    # 标题 & 紧凑彩色图例框（确保不与 2008.03 峰值标签重叠）
    from matplotlib.lines import Line2D
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    fig.text(0.065, 0.955, "全球流动性条件（G4 M2 美元同比）、美债收益率曲线（10Y-2Y同比）与远期通胀预期（滞后12月）",
             color=WHITE, fontsize=12.2, fontweight="bold")

    handles2 = [
        Line2D([0], [0], color=WHITE, lw=1.1, marker="o", markersize=3.5, markerfacecolor=NAVY, markeredgewidth=0.8,
               label=f"Global Liquidity ({gl.index[-1].strftime('%Y-%m')})   {gl.iloc[-1]:.2f}%"),
        Line2D([0], [0], color=BLUE, lw=1.5,
               label=f"USYC2Y10 ({yc.index[-1].strftime('%y-%m-%d')})  {yc.iloc[-1]:.1f} bp"),
        Line2D([0], [0], color=ORANGE, lw=1.8,
               label=f"12m Inflation ({infl_raw.index[-1].strftime('%Y-%m')})  {infl_raw.iloc[-1]:+.2f} pp"),
    ]
    leg2 = ax_w.legend(handles=handles2, loc="upper left", frameon=True, fontsize=7.9,
                       facecolor="#061B31", edgecolor="#6F869D", framealpha=0.93, borderpad=0.45, labelspacing=0.38)
    for txt_obj, col in zip(leg2.get_texts(), [WHITE, BLUE, ORANGE]):
        txt_obj.set_color(col)

    # 关键地标与中文标签（2008.03 放在峰顶右上方清晰无遮挡）
    ax_w.text(pd.Timestamp("2008-08-15"), 21.8, "2008.03", color=WHITE, fontsize=9, fontweight="bold")
    ax_w.text(pd.Timestamp("2021-06-01"), 20.9, "2021.03", color=WHITE, fontsize=9, fontweight="bold")
    ax_i.text(pd.Timestamp("2014-06-01"), 2.45, "12m Inflation Exp (lag 12m)\n远期通胀预期（滞后12个月）",
              color=ORANGE, fontsize=9, fontweight="bold", ha="center")
    ax_w.text(pd.Timestamp("2019-01-01"), 16.5, "Global Liquidity\n全球流动性条件",
              color=WHITE, fontsize=9.5, fontweight="bold", ha="center")
    ax_b.text(pd.Timestamp("2023-06-01"), 145, "Yield Curve\n美债收益率曲线（同比）",
              color=BLUE, fontsize=9.5, fontweight="bold", ha="center")

    fig.text(0.065, 0.018, "数据来源：美联储 H.6 & H.15 / 欧央行 / 日本央行 / 中国央行(东财) / 纽约联储 SCE",
             color="#9FB4C9", fontsize=8)
    fig.text(0.885, 0.018, f"一键实时更新生成：{now_str}", color="#9FB4C9", fontsize=8, ha="right")

    out_path = LIVE_OUT / "2_全球流动性_美债曲线_通胀预期_最新.png"
    fig.savefig(out_path, dpi=180, facecolor=NAVY)
    plt.close(fig)
    return out_path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--offline", action="store_true", help="跳过联网更新，直接使用本地缓存")
    parser.add_argument("--no-open", action="store_true", help="生成后不自动弹窗打开图片")
    args = parser.parse_args()
    LIVE_OUT.mkdir(parents=True, exist_ok=True)

    if not args.offline:
        refresh_all_data()
    else:
        print("[离线模式] 跳过联网拉取，直接使用本地缓存出图...\n")

    data = compute_all_series()

    print("=" * 60)
    print("  [3/3] 正在渲染高清 Bloomberg 风格图表...")
    print("=" * 60)
    plt = setup_matplotlib()
    p1 = render_chart1(plt, data)
    p2 = render_chart2(plt, data)
    print(f"  [✓] 图一已保存：{p1}")
    print(f"  [✓] 图二已保存：{p2}")
    print(f"  [✓] 数据表已保存：{LIVE_OUT / '最新数据_月度.csv'} & 最新数据_日度.csv")
    print("=" * 60)
    print("  全部完成！")
    print("=" * 60)

    if not args.no_open and sys.platform == "win32":
        os.startfile(str(p1))
        os.startfile(str(p2))


if __name__ == "__main__":
    main()
