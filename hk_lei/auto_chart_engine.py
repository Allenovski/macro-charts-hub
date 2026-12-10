r"""HK LEI / HSI (lag 10w) Automated Incremental Updater & Bloomberg-Style Chart Engine.

Uses the bundled data/ cache. Supports:
  - Fast incremental updates of ^HSI, FX (CNY/HKD, USD/HKD), and 989 HKEX Main Board equities
  - Verified Blue Line: HSI 52-week (364d) YoY point change, shifted left 70 calendar days
  - Verified White Line:
      * sma250 (R2 Rank #1, default): 989-stock NetTurnRatio * prior-year listings,
        cumulative C_t -> Z_t = C_t - SMA250(C_t) -> YTD net change * 3.123603
      * yoy364 (R2 high-increment variant, 18/20 directions): YTD cumsum minus prior 364d * 1.932684
  - Thread-safe headless HD rendering (pure matplotlib OO Figure/FigureCanvasAgg)
  - CLI modes: --no-update, --force, --range all|10y|5y|3y, --model sma250|yoy364
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Optional

import numpy as np
import pandas as pd
import requests
import matplotlib
matplotlib.use("Agg")
from matplotlib import font_manager
_fonts = {f.name for f in font_manager.fontManager.ttflist}
matplotlib.rcParams["font.sans-serif"] = [f for f in ["Noto Sans CJK SC", "WenQuanYi Micro Hei", "WenQuanYi Zen Hei", "Droid Sans Fallback", "Microsoft YaHei", "SimHei", "PingFang SC"] if f in _fonts] + ["DejaVu Sans"]
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.dates import DateFormatter, MonthLocator, YearLocator
from matplotlib.figure import Figure
from matplotlib.patches import Rectangle
from matplotlib.ticker import FuncFormatter

ROOT = Path(__file__).resolve().parent
LIVE_CACHE = ROOT / "data"
AUTO_OUT = ROOT / "outputs" / "auto"
SFC_PATH = ROOT / "sfc_listings.csv"

os.environ.setdefault("MPLCONFIGDIR", str(AUTO_OUT / ".mplconfig"))

# Verified R2 parameters
SCALE_SMA250 = 3.123602676246
SCALE_YOY364 = 1.9815  # calibrated for BroadAll traded NetTurnRatio_listed YSum-Prior/364c
AXIS_FACTOR = 690.4855202521658 / 83.53526199204894

# Bloomberg dark-navy palette
NAVY = "#00193A"
NAVY_DARK = "#03162F"
WHITE = "#F4F6FC"
BLUE = "#4495EF"
RED_LINE = "#BB4D60"
GRID_COLOR = "#8393A6"

ProgressCallback = Optional[Callable[[float, str], None]]


def _emit(cb: ProgressCallback, pct: float, msg: str) -> None:
    if cb is not None:
        cb(max(0.0, min(1.0, pct)), msg)


def ensure_live_cache(cb: ProgressCallback = None) -> None:
    AUTO_OUT.mkdir(parents=True, exist_ok=True)


def _make_session(pool_size: int = 28) -> requests.Session:
    s = requests.Session()
    adapter = requests.adapters.HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    s.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    return s


def _fetch_yahoo_chart(
    session: requests.Session,
    ticker: str,
    period1: int,
    period2: int,
    timeout: int = 10,
) -> Optional[pd.DataFrame]:
    enc = requests.utils.quote(ticker, safe="")
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{enc}"
        f"?period1={period1}&period2={period2}&interval=1d&includeAdjustedClose=true"
    )
    for attempt in range(2):
        try:
            r = session.get(url, timeout=timeout)
            if r.status_code != 200:
                time.sleep(0.2 * (attempt + 1))
                continue
            j = r.json()
            res_list = (j.get("chart") or {}).get("result")
            if not res_list:
                return None
            res = res_list[0]
            ts = res.get("timestamp")
            if not ts:
                return None
            q = res["indicators"]["quote"][0]
            adj_list = res["indicators"].get("adjclose")
            adj = adj_list[0].get("adjclose", q["close"]) if adj_list else q["close"]
            # Convert UTC timestamps to HKT calendar dates for HK market alignment
            dates = (
                pd.to_datetime(ts, unit="s", utc=True)
                .tz_convert("Asia/Hong_Kong")
                .strftime("%Y-%m-%d")
            )
            df = pd.DataFrame(
                {
                    "close": pd.to_numeric(q.get("close"), errors="coerce"),
                    "adjclose": pd.to_numeric(adj, errors="coerce"),
                    "volume": pd.to_numeric(q.get("volume"), errors="coerce"),
                },
                index=dates,
            )
            df = df[~df.index.duplicated(keep="last")].dropna(subset=["close"])
            return df if len(df) > 0 else None
        except Exception:
            time.sleep(0.2 * (attempt + 1))
    return None


def _get_hkt_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))


def _read_sync_meta() -> dict:
    p = LIVE_CACHE / "sync_meta.json"
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _write_sync_meta(meta: dict) -> None:
    (LIVE_CACHE / "sync_meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def update_live_data(force: bool = False, cb: ProgressCallback = None) -> dict:
    """Incrementally update HSI, FX, and 989 HKEX equities in `data/`.

    Never crashes on offline/partial failures: preserves existing cache and reports status.
    """
    ensure_live_cache(cb)
    now_hkt = _get_hkt_now()
    today_str = now_hkt.strftime("%Y-%m-%d")
    meta = _read_sync_meta()

    # Load current cache dates
    hsi_path = LIVE_CACHE / "hsi_live.csv"
    panel_path = LIVE_CACHE / "panel_ohlcv_live.npz"
    fx_path = LIVE_CACHE / "fx_hkma_live.csv"

    hsi_df = pd.read_csv(hsi_path)
    hsi_df["date"] = hsi_df["date"].astype(str)
    hsi_last = hsi_df["date"].max()

    with np.load(panel_path, allow_pickle=False) as z:
        panel_dates = z["dates"].astype(str)
        tickers = z["tickers"].astype(str)
        panel_last = str(panel_dates[-1])

    # Smart cooldown: if synced within last 15 minutes AND panel is already aligned with HSI, skip network
    last_sync_ts = float(meta.get("last_sync_epoch", 0.0))
    if (
        not force
        and (time.time() - last_sync_ts) < 900
        and panel_last >= hsi_last
        and meta.get("last_sync_ok", False)
        and not meta.get("retry_panel")
    ):
        _emit(cb, 0.72, f"行情已是最新（上次同步 {meta.get('last_sync_hkt', '')}），直接使用本地缓存")
        return {
            "updated": False,
            "skipped_recent": True,
            "hsi_last": hsi_last,
            "panel_last": panel_last,
            "stocks_ok": meta.get("stocks_ok", len(tickers)),
            "stocks_total": len(tickers),
            "note": "15 分钟内已同步，直接复用最新缓存",
        }

    session = _make_session(pool_size=28)
    p2 = int(time.time()) + 86400

    # 1. Incremental ^HSI update
    _emit(cb, 0.08, "① 正在拉取恒生指数 (^HSI) 最新日频行情...")
    hsi_start_dt = pd.Timestamp(hsi_last) - pd.Timedelta(days=14)
    hsi_p1 = int(hsi_start_dt.timestamp())
    new_hsi = _fetch_yahoo_chart(session, "^HSI", hsi_p1, p2, timeout=12)
    hsi_added = 0
    if new_hsi is not None and len(new_hsi) > 0:
        old_idx = hsi_df.set_index("date")[["close", "adjclose", "volume"]]
        new_hsi.index.name = "date"
        combined = pd.concat([old_idx, new_hsi], axis=0)
        combined = combined[~combined.index.duplicated(keep="last")].sort_index()
        hsi_added = max(0, len(combined) - len(old_idx))
        combined.reset_index().to_csv(hsi_path, index=False)
        hsi_last = str(combined.index[-1])
        _emit(cb, 0.14, f"恒指已更新至 {hsi_last}（新增 {hsi_added} 个交易日）")
    else:
        _emit(cb, 0.14, f"恒指在线拉取失败，沿用本地缓存（截至 {hsi_last}）")
        return {
            "updated": False,
            "offline_fallback": True,
            "hsi_last": hsi_last,
            "panel_last": panel_last,
            "stocks_ok": 0,
            "stocks_total": len(tickers),
            "note": "网络不可达，已自动回退本地缓存",
        }

    # 2. Incremental FX update (HKMA API + Yahoo fallback for CNY/HKD & USD/HKD)
    _emit(cb, 0.17, "② 正在更新港元汇率 (HKMA / Yahoo)...")
    fx_updated = False
    try:
        r_fx = session.get(
            "https://api.hkma.gov.hk/public/market-data-and-statistics/"
            "monthly-statistical-bulletin/er-ir/er-eeri-daily?pagesize=60",
            timeout=12,
        )
        if r_fx.status_code == 200:
            recs = (r_fx.json().get("result") or {}).get("records") or []
            if recs:
                fx_old = pd.read_csv(fx_path)
                fx_new = pd.DataFrame(recs)
                dcol = "end_of_day" if "end_of_day" in fx_old.columns else fx_old.columns[0]
                if dcol in fx_new.columns:
                    fx_comb = pd.concat([fx_old, fx_new], ignore_index=True)
                    fx_comb = fx_comb.drop_duplicates(subset=[dcol], keep="last").sort_values(dcol)
                    fx_comb.to_csv(fx_path, index=False)
                    fx_updated = True
    except Exception:
        pass

    # Check if 989-stock panel even needs incremental download
    if not force and panel_last >= hsi_last and not meta.get("retry_panel"):
        _emit(cb, 0.72, f"989 只港股宽样本已对齐至 {panel_last}，无需重复拉取")
        _write_sync_meta(
            {
                "last_sync_epoch": time.time(),
                "last_sync_hkt": now_hkt.strftime("%Y-%m-%d %H:%M:%S"),
                "last_sync_ok": True,
                "hsi_last": hsi_last,
                "panel_last": panel_last,
                "stocks_ok": len(tickers),
            }
        )
        return {
            "updated": hsi_added > 0,
            "fx_fallback": not fx_updated,
            "hsi_last": hsi_last,
            "panel_last": panel_last,
            "stocks_ok": len(tickers),
            "stocks_total": len(tickers),
            "note": f"行情已同步至 {panel_last}",
        }

    # 3. Fast parallel incremental download for all 989 HKEX stocks (only missing window + 10d overlap!)
    panel_start_dt = pd.Timestamp(panel_last) - pd.Timedelta(days=10)
    panel_p1 = int(panel_start_dt.timestamp())
    total = len(tickers)
    _emit(cb, 0.20, f"③ 正在增量拉取 {total} 只港股最新行情 ({panel_start_dt.strftime('%Y-%m-%d')} 至今)...")

    new_frames: dict[str, pd.DataFrame] = {}

    def _job(tk: str):
        return tk, _fetch_yahoo_chart(session, tk, panel_p1, p2, timeout=10)

    done = 0
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=24) as ex:
        for tk, df in ex.map(_job, tickers.tolist()):
            done += 1
            if df is not None and len(df) > 0:
                new_frames[tk] = df
            if done % 50 == 0 or done == total:
                frac = 0.20 + 0.50 * (done / total)
                _emit(
                    cb,
                    frac,
                    f"③ 正在增量同步港股宽样本：{done}/{total}（成功 {len(new_frames)}，耗时 {time.time()-t0:.0f}s）",
                )

    if len(new_frames) < 100:
        _emit(cb, 0.72, f"增量拉取有效股票过少 ({len(new_frames)})，保留原有缓存（截至 {panel_last}）")
        return {
            "updated": False,
            "partial_fallback": True,
            "hsi_last": hsi_last,
            "panel_last": panel_last,
            "stocks_ok": len(new_frames),
            "stocks_total": total,
            "note": "个股网络拉取受限，已保留本地缓存",
        }

    # 4. Merge incremental frames into live compressed npz panel
    _emit(cb, 0.73, "④ 正在合并增量数据并写入本地高速缓存...")
    with np.load(panel_path, allow_pickle=False) as z:
        old_dates = z["dates"].astype(str)
        old_tickers = z["tickers"].astype(str)
        mats = {k: z[k].copy() for k in ("close", "adjclose", "volume")}

    all_new_dates = sorted(set().union(*(df.index for df in new_frames.values())))
    merged_dates = sorted(set(old_dates.tolist()) | set(all_new_dates))
    date_to_row = {d: i for i, d in enumerate(merged_dates)}
    ticker_to_col = {t: j for j, t in enumerate(old_tickers.tolist())}

    nD, nT = len(merged_dates), len(old_tickers)
    out_mats = {k: np.full((nD, nT), np.nan, dtype=np.float32) for k in mats}

    old_rows = np.array([date_to_row[d] for d in old_dates], dtype=np.int64)
    for k in mats:
        out_mats[k][old_rows, :] = mats[k]

    for tk, df in new_frames.items():
        col = ticker_to_col.get(tk)
        if col is None:
            continue
        rows = np.array([date_to_row[d] for d in df.index], dtype=np.int64)
        for k in out_mats:
            vals = df[k].to_numpy(dtype=np.float32)
            # Only overwrite finite values so we never blank out good history with NaNs
            good = np.isfinite(vals)
            if good.any():
                out_mats[k][rows[good], col] = vals[good]

    tmp_npz = LIVE_CACHE / "panel_ohlcv_live.tmp.npz"
    np.savez_compressed(
        tmp_npz,
        dates=np.array(merged_dates),
        tickers=old_tickers,
        **out_mats,
    )
    os.replace(tmp_npz, panel_path)
    panel_last = str(merged_dates[-1])

    _write_sync_meta(
        {
            "last_sync_epoch": time.time(),
            "last_sync_hkt": now_hkt.strftime("%Y-%m-%d %H:%M:%S"),
            "last_sync_ok": True,
            "hsi_last": hsi_last,
            "panel_last": panel_last,
            "stocks_ok": len(new_frames),
            "retry_panel": len(new_frames) < total,
        }
    )
    return {
        "updated": True,
        "fx_fallback": not fx_updated,
        "partial_fallback": len(new_frames) < total,
        "hsi_last": hsi_last,
        "panel_last": panel_last,
        "stocks_ok": len(new_frames),
        "stocks_total": total,
        "elapsed_sec": round(time.time() - t0, 1),
        "note": f"已增量同步 {len(new_frames)}/{total} 只港股至 {panel_last}",
    }


def compute_series(model: str = "sma250", cb: ProgressCallback = None) -> dict:
    """Compute verified Blue (HSI lag 10w) and White (HK LEI proxy) series from live cache."""
    ensure_live_cache(cb)
    _emit(cb, 0.78, "⑤ 正在计算恒指同比 (lag 10w) 与 989 股港股成交额广度指标...")

    hsi_df = pd.read_csv(LIVE_CACHE / "hsi_live.csv", parse_dates=["date"])
    hsi = (
        hsi_df.drop_duplicates(subset=["date"], keep="last")
        .set_index("date")["close"]
        .astype(float)
        .sort_index()
        .dropna()
    )

    # Blue trace: HSI(s) - HSI(first quote on or after s - 364d), plotted at s - 70d
    prior_hsi = hsi.reindex(
        hsi.index - pd.Timedelta(days=364), method="bfill", tolerance=pd.Timedelta(days=10)
    )
    blue_raw = pd.Series(hsi.to_numpy() - prior_hsi.to_numpy(), index=hsi.index).dropna()
    blue_latest_obs_date = blue_raw.index[-1]
    blue_latest_val = float(blue_raw.iloc[-1])
    blue_display = blue_raw.copy()
    blue_display.index = blue_display.index - pd.Timedelta(days=70)

    # White trace: BroadAll traded NetTurnRatio_listed
    meta = pd.read_csv(LIVE_CACHE / "universe_meta.csv", dtype={"code": str}).set_index("yahoo_ticker")
    fx = (
        pd.read_csv(LIVE_CACHE / "fx_hkma_live.csv", parse_dates=["end_of_day"])
        .drop_duplicates(subset=["end_of_day"], keep="last")
        .set_index("end_of_day")
        .sort_index()
    )

    with np.load(LIVE_CACHE / "panel_ohlcv_live.npz", allow_pickle=False) as panel:
        panel_days = pd.DatetimeIndex(panel["dates"])
        # Intersect HSI trading calendar with panel calendar so partial/today dates never crash
        calendar = hsi.index.intersection(panel_days).sort_values()
        pos = panel_days.get_indexer(calendar)
        px = panel["close"][pos]
        adj = panel["adjclose"][pos]
        vol = panel["volume"][pos]
        tickers = panel["tickers"].astype(str)

    # Forward-fill FX smoothly (unlimited ffill so brand-new days beyond HKMA monthly lag never turn NaN)
    rates = {
        "CNY": pd.to_numeric(fx["cny"], errors="coerce").dropna().reindex(calendar, method="ffill").bfill().to_numpy(),
        "USD": pd.to_numeric(fx["usd"], errors="coerce").dropna().reindex(calendar, method="ffill").bfill().to_numpy(),
        "HKD": np.ones(len(calendar), dtype=float),
    }

    advances = np.zeros(len(calendar), dtype=float)
    declines = np.zeros(len(calendar), dtype=float)
    active = np.zeros(len(calendar), dtype=int)

    for j, ticker in enumerate(tickers):
        if ticker not in meta.index:
            continue
        r = meta.loc[ticker]
        code_str = str(r["code"])
        name_str = str(r["name"])
        ccy = "CNY" if code_str.startswith("8") else ("USD" if name_str.endswith("-U") else "HKD")

        c = px[:, j].astype(float)
        a = adj[:, j].astype(float)
        v = vol[:, j].astype(float)
        good = np.flatnonzero(np.isfinite(c) & (c > 0) & np.isfinite(a) & (a > 0) & np.isfinite(v) & (v > 0))
        if len(good) < 2:
            continue
        short_gap = np.diff(good) <= 10
        prev = good[:-1][short_gap]
        cur = good[1:][short_gap]
        active[cur] += 1
        turnover = c[cur] * v[cur] * rates[ccy][cur]
        advances[cur] += np.where(a[cur] > a[prev], turnover, 0.0)
        declines[cur] += np.where(a[cur] < a[prev], turnover, 0.0)

    # Drop any ultra-thin trailing partial day (< 15% of recent median active stocks, e.g. half-day glitch)
    active_s = pd.Series(active, index=calendar)
    med_active = active_s.rolling(20, min_periods=5).median().shift(1)
    while len(calendar) > 300 and active_s.iloc[-1] < 0.15 * float(med_active.iloc[-1]):
        calendar = calendar[:-1]
        advances = advances[:-1]
        declines = declines[:-1]
        active_s = active_s.iloc[:-1]
        med_active = med_active.iloc[:-1]

    sfc = pd.read_csv(SFC_PATH).set_index("year").sort_index()
    total_listed = sfc["main_board"] + sfc["gem"]
    # Future-proof: forward-fill last known year's listing count for 2026+
    full_years = pd.Index(range(int(total_listed.index.min()), int(calendar.year.max()) + 2))
    total_listed = total_listed.reindex(full_years).ffill().bfill()
    listings = total_listed.reindex(calendar.year - 1).to_numpy(dtype=float)

    moved = advances + declines
    flow = pd.Series(
        np.divide(
            (advances - declines) * listings,
            moved,
            out=np.full(len(calendar), np.nan),
            where=moved > 0,
        ),
        index=calendar,
    ).dropna()

    if model == "yoy364":
        # High-increment R2 variant: YTD cumsum(d) minus prior 364d YTD cumsum(d)
        ysum = flow.groupby(flow.index.year).cumsum()
        prior_y = ysum.reindex(
            ysum.index - pd.Timedelta(days=364), method="ffill", tolerance=pd.Timedelta(days=10)
        )
        white = pd.Series(
            (ysum.to_numpy() - prior_y.to_numpy()) * SCALE_YOY364, index=ysum.index
        ).dropna()
        model_desc = "White  d = prior listings × (upTurn−downTurn)/(upTurn+downTurn)  ·  1.9815 × [YTD(Σd) − prior364d]"
        model_tag = "R2 YoY364 (r_diff=0.795, 18/20 dir)"
    else:
        # Default R2 Rank #1 champion: YDelta of [CumSum(d) - SMA250(CumSum(d))]
        cumulative = flow.cumsum()
        z = (cumulative - cumulative.rolling(250, min_periods=250).mean()).dropna()
        prev_dec = pd.DatetimeIndex([pd.Timestamp(yr - 1, 12, 31) for yr in z.index.year.unique()])
        base = z.reindex(prev_dec, method="ffill", tolerance=pd.Timedelta(days=12))
        base.index = base.index.year + 1
        ref = base.reindex(z.index.year).to_numpy()
        white = ((z - ref) * SCALE_SMA250).dropna()
        model_desc = "White  d = prior listings × (upTurn−downTurn)/(upTurn+downTurn)  ·  3.1236 × YTD change of [Σd − SMA250(Σd)]"
        model_tag = "R2 SMA250 (r=0.876, end_r=0.922)"

    return {
        "hsi": hsi,
        "blue_display": blue_display,
        "blue_raw": blue_raw,
        "blue_latest_obs_date": blue_latest_obs_date,
        "blue_latest_val": blue_latest_val,
        "white": white,
        "white_latest_date": white.index[-1],
        "white_latest_val": float(white.iloc[-1]),
        "active_latest": int(active_s.loc[white.index[-1]]) if white.index[-1] in active_s.index else int(active_s.iloc[-1]),
        "tickers_total": len(tickers),
        "model": model,
        "model_desc": model_desc,
        "model_tag": model_tag,
    }


def render_bloomberg_chart(
    data: dict,
    out_path: Path,
    date_range: str = "all",
    sync_status: str = "",
    cb: ProgressCallback = None,
) -> Path:
    """Render a crisp Bloomberg dark-navy HD chart using thread-safe OO matplotlib."""
    _emit(cb, 0.86, "⑥ 正在绘制彭博深蓝风格高清图表...")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    blue = data["blue_display"]
    white = data["white"]
    latest_date = max(data["white_latest_date"], data["blue_latest_obs_date"])

    # Determine dynamic X-axis range
    if date_range == "3y":
        start = latest_date - pd.DateOffset(years=3)
        stop = latest_date + pd.DateOffset(months=4)
        range_label = "3Y"
    elif date_range == "5y":
        start = latest_date - pd.DateOffset(years=5)
        stop = latest_date + pd.DateOffset(months=6)
        range_label = "5Y"
    elif date_range == "10y":
        start = latest_date - pd.DateOffset(years=10)
        stop = latest_date + pd.DateOffset(months=9)
        range_label = "10Y"
    else:
        start = pd.Timestamp("2006-08-15")
        stop = pd.Timestamp(latest_date.year + 1, 10, 1)
        range_label = "2007-NOW"

    b_view = blue.loc[start:stop]
    w_view = white.loc[start:stop]

    fig = Figure(figsize=(16, 8), dpi=135, facecolor=NAVY)
    canvas = FigureCanvasAgg(fig)

    left, right_edge = 0.048, 0.946
    ax = fig.add_axes([left, 0.135, right_edge - left, 0.802], facecolor=NAVY)
    right = ax.twinx()
    ax.set_zorder(1)
    ax.patch.set_visible(False)
    right.set_zorder(2)
    right.patch.set_visible(False)

    ax.set_xlim(start, stop)

    # Dynamic safe Y limits preserving exact aligned zero line
    b_min = float(b_view.min()) if len(b_view) else -20000.0
    b_max = float(b_view.max()) if len(b_view) else 15000.0
    w_min = float(w_view.min()) if len(w_view) else -150000.0
    w_max = float(w_view.max()) if len(w_view) else 100000.0

    if date_range == "all":
        ylo = min(-24000.0, b_min * 1.12, (w_min / AXIS_FACTOR) * 1.12)
        yhi = max(16550.0, b_max * 1.12, (w_max / AXIS_FACTOR) * 1.12)
    else:
        ylo = min(-12000.0, b_min * 1.18, (w_min / AXIS_FACTOR) * 1.18)
        yhi = max(11500.0, b_max * 1.18, (w_max / AXIS_FACTOR) * 1.18)

    ax.set_ylim(ylo, yhi)
    right.set_ylim(ylo * AXIS_FACTOR, yhi * AXIS_FACTOR)

    lticks = np.arange(int(np.floor(ylo / 5000) * 5000), int(np.ceil(yhi / 5000) * 5000) + 1, 5000)
    lticks = lticks[(lticks >= ylo + 500) & (lticks <= yhi - 500)]
    ax.set_yticks(lticks)
    ax.yaxis.set_major_formatter(FuncFormatter(lambda y, pos: f"{y/1000:g}k" if y else "0"))

    r_lo, r_hi = ylo * AXIS_FACTOR, yhi * AXIS_FACTOR
    rticks = np.arange(int(np.floor(r_lo / 50000) * 50000), int(np.ceil(r_hi / 50000) * 50000) + 1, 50000)
    rticks = rticks[(rticks >= r_lo + 4000) & (rticks <= r_hi - 4000)]
    right.set_yticks(rticks)
    right.yaxis.set_major_formatter(
        FuncFormatter(lambda y, pos: "0" if y == 0 else (f"{y/1e6:.2g}M" if abs(y) >= 100000 else f"{y/1000:,.0f}k"))
    )

    ax.xaxis.set_major_locator(YearLocator())
    ax.xaxis.set_major_formatter(DateFormatter("%Y"))
    ax.xaxis.set_minor_locator(MonthLocator(bymonth=(4, 7, 10)))
    ax.grid(axis="both", linestyle=(0, (1.6, 2.4)), color=GRID_COLOR, alpha=0.52, linewidth=0.55)

    # Reference lines (+10,000 red warning line, 0 axis, latest white subtle horizontal cursor)
    ax.axhline(10000, color=RED_LINE, lw=0.85, zorder=1)
    ax.axhline(0, color="#687E96", lw=0.50, alpha=0.80)
    right.axhline(data["white_latest_val"], color="#9FB5CC", lw=0.55, alpha=0.55, linestyle="-", zorder=1)

    for spine in ax.spines.values():
        spine.set_color("#627A92")
        spine.set_linewidth(0.75)
    for spine in right.spines.values():
        spine.set_visible(False)

    ax.tick_params(axis="both", which="major", colors="#CFDBEA", labelsize=8.5, length=3.5, pad=4)
    ax.tick_params(axis="y", colors="#92BDEA")
    ax.tick_params(axis="x", which="minor", color="#607B94", length=2)
    right.tick_params(axis="y", colors=WHITE, labelsize=8.5, length=3.5, pad=5)

    # Plot curves
    lw_b = 0.82 if date_range == "all" else 1.25
    lw_w = 0.95 if date_range == "all" else 1.45
    ax.plot(b_view.index, b_view.to_numpy(), color=BLUE, lw=lw_b, alpha=0.97, zorder=3)
    right.plot(w_view.index, w_view.to_numpy(), color=WHITE, lw=lw_w, alpha=0.98, zorder=4)

    # Highlight latest endpoints with crisp markers
    if len(b_view):
        ax.scatter([b_view.index[-1]], [b_view.iloc[-1]], color=BLUE, s=22, zorder=6, edgecolors=NAVY, linewidths=0.6)
    if len(w_view):
        right.scatter([w_view.index[-1]], [w_view.iloc[-1]], color=WHITE, s=26, zorder=7, edgecolors=NAVY, linewidths=0.6)
        # Bloomberg-style callout pointing to latest HK LEI point
        right.annotate(
            f"HSI LEI  ({data['white_latest_val']/1000:+.1f}k)",
            (w_view.index[-1], w_view.iloc[-1]),
            xytext=(-98, -2),
            textcoords="offset points",
            ha="right",
            va="center",
            fontsize=8.6,
            fontweight="bold",
            color=WHITE,
            arrowprops=dict(arrowstyle="-", color="#B9CBE0", lw=0.7, shrinkA=4, shrinkB=4),
            zorder=8,
        )

    # Historical peak callouts when visible
    for obs_str, label in [("2018-01-23", "01/23/2018"), ("2021-03-18", "03/18/2021")]:
        t = pd.Timestamp(obs_str) - pd.Timedelta(days=70)
        if start <= t <= stop and len(b_view):
            idx_pos = b_view.index.get_indexer([t], method="nearest")[0]
            t_near = b_view.index[idx_pos]
            if abs((t_near - t).days) <= 5:
                ax.annotate(
                    label,
                    (t_near, b_view.iloc[idx_pos]),
                    xytext=(0, 18),
                    textcoords="offset points",
                    ha="center",
                    fontsize=8.6,
                    fontweight="bold",
                    color="#D4E8FF",
                    arrowprops=dict(arrowstyle="-", color=BLUE, lw=0.65, shrinkA=3, shrinkB=3),
                    zorder=8,
                )

    # Top-left Bloomberg Legend Box
    legend = fig.add_axes([left + 0.008, 0.868, 0.215, 0.062], facecolor=NAVY_DARK, zorder=10)
    legend.set_xticks([])
    legend.set_yticks([])
    for spine in legend.spines.values():
        spine.set_color("#47647F")
        spine.set_linewidth(0.75)

    b_leg_str = f"{data['blue_latest_val']:+,.2f}"
    w_leg_str = (
        f"{data['white_latest_val']/1e6:+.3f}M"
        if abs(data["white_latest_val"]) >= 100000
        else f"{data['white_latest_val']:+,.0f}"
    )
    for y, color, label, value in [
        (0.70, BLUE, f"HSI (lag 10w)", b_leg_str),
        (0.27, WHITE, f"HK LEI (proxy)", w_leg_str),
    ]:
        legend.add_patch(Rectangle((0.038, y - 0.095), 0.028, 0.19, fc=color, ec="none", transform=legend.transAxes))
        legend.text(0.088, y, label, color=color, va="center", fontsize=9.4, family="DejaVu Sans")
        legend.text(0.965, y, value, color=color, va="center", ha="right", fontsize=9.4, fontweight="bold", family="DejaVu Sans")

    # Header & Footer metadata
    obs_date_str = data["white_latest_date"].strftime("%d %b %Y").upper()
    hsi_obs_str = data["blue_latest_obs_date"].strftime("%Y-%m-%d")
    now_str = _get_hkt_now().strftime("%Y-%m-%d %H:%M HKT")

    fig.text(
        left,
        0.962,
        f"HSI (lag 10w)   vs   HK LEI  [AUTO MONITOR · {range_label}]",
        color="#E2EDF8",
        size=10.5,
        weight="bold",
        family="DejaVu Sans",
    )
    fig.text(
        right_edge,
        0.962,
        f"LATEST DATA: {obs_date_str}   |   HSI OBS: {hsi_obs_str}   ·   ACTIVE: {data['active_latest']}/{data['tickers_total']}",
        ha="right",
        color="#ACBFD1",
        size=8.4,
        family="DejaVu Sans",
    )
    fig.text(
        left,
        0.064,
        "Blue   HSI(s) − HSI(first quote on or after s − 364d), plotted at s − 70d    ·    verified r = 0.9985",
        color="#83B5ED",
        size=8.8,
        family="DejaVu Sans",
    )
    fig.text(
        left,
        0.033,
        f"{data['model_desc']}    ·    {data['model_tag']}",
        color=WHITE,
        size=8.4,
        family="DejaVu Sans",
    )
    fig.text(
        right_edge,
        0.033,
        f"Generated {now_str}",
        ha="right",
        color="#9BAFC4",
        size=8.0,
        family="DejaVu Sans",
    )

    canvas.print_png(str(out_path))
    return out_path


def run_auto_pipeline(
    do_update: bool = True,
    force_update: bool = False,
    date_range: str = "all",
    model: str = "sma250",
    cb: ProgressCallback = None,
) -> dict:
    """Full pipeline: optional incremental sync -> compute -> save latest & dated PNG + CSV."""
    sync_info = {"updated": False, "note": "离线缓存模式（未联网刷新）"}
    if do_update:
        sync_info = update_live_data(force=force_update, cb=cb)
    else:
        ensure_live_cache(cb)
        _emit(cb, 0.45, "离线秒出模式：跳过网络同步，直接读取本地缓存...")

    data = compute_series(model=model, cb=cb)

    latest_png = AUTO_OUT / "HK_LEI_latest.png"
    dated_png = AUTO_OUT / f"HK_LEI_{data['white_latest_date'].strftime('%Y-%m-%d')}.png"
    latest_csv = AUTO_OUT / "HK_LEI_latest_data.csv"

    render_bloomberg_chart(data, latest_png, date_range=date_range, sync_status=sync_info.get("note", ""), cb=cb)
    shutil.copy2(latest_png, dated_png)

    # Export clean daily table for Excel/analysis
    export_df = pd.concat(
        [
            data["hsi"].rename("HSI_close"),
            data["blue_raw"].rename("HSI_YoY_52w"),
            data["blue_display"].rename("HSI_lag10w_plotted"),
            data["white"].rename("HK_LEI_proxy"),
        ],
        axis=1,
        sort=True,
    )
    export_df.index.name = "date"
    export_df.to_csv(latest_csv, date_format="%Y-%m-%d", float_format="%.6f")

    _emit(cb, 1.0, f"出图完成！最新交易日：{data['white_latest_date'].strftime('%Y-%m-%d')}")
    return {
        "latest_png": latest_png,
        "dated_png": dated_png,
        "latest_csv": latest_csv,
        "sync_info": sync_info,
        "blue_latest_obs_date": data["blue_latest_obs_date"].strftime("%Y-%m-%d"),
        "blue_latest_val": data["blue_latest_val"],
        "white_latest_date": data["white_latest_date"].strftime("%Y-%m-%d"),
        "white_latest_val": data["white_latest_val"],
        "active_latest": data["active_latest"],
        "tickers_total": data["tickers_total"],
        "model": model,
        "date_range": date_range,
    }


def _cli() -> int:
    parser = argparse.ArgumentParser(description="HK LEI / HSI (lag 10w) 自动更新与出图引擎")
    parser.add_argument("--no-update", action="store_true", help="跳过联网更新，直接用本地缓存秒出图")
    parser.add_argument("--force", action="store_true", help="忽略 15 分钟冷却，强制重新拉取增量行情")
    parser.add_argument("--range", dest="date_range", choices=["all", "10y", "5y", "3y"], default="all")
    parser.add_argument("--model", choices=["sma250", "yoy364"], default="sma250")
    args = parser.parse_args()

    def _console_cb(pct: float, msg: str) -> None:
        print(f"[{pct*100:5.1f}%] {msg}", flush=True)

    res = run_auto_pipeline(
        do_update=not args.no_update,
        force_update=args.force,
        date_range=args.date_range,
        model=args.model,
        cb=_console_cb,
    )
    print("\n================ 最新指标快照 ================")
    print(f"最新数据日期 : {res['white_latest_date']} (有效港股 {res['active_latest']}/{res['tickers_total']})")
    print(f"HSI (lag 10w): {res['blue_latest_val']:+,.2f}  (观测日 {res['blue_latest_obs_date']})")
    print(f"HK LEI proxy : {res['white_latest_val']:+,.2f}")
    print(f"最新图表路径 : {res['latest_png']}")
    print(f"归档图表路径 : {res['dated_png']}")
    print(f"最新数据表格 : {res['latest_csv']}")
    print("==============================================")

    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
