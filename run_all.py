"""Run independent chart modules and publish a dated, machine-readable manifest."""
import argparse
from contextlib import contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / ".runtime"
LATEST = ROOT / "outputs/latest"
WEEKLY_MODULES = ("hk_lei", "global_liquidity", "sh_sentiment")
FILES = {
    "hk_lei": ["01_hk_lei.png"],
    "global_liquidity": ["02_global_liquidity_lei.png", "03_global_liquidity_yc_infl.png"],
    "sh_sentiment": ["04_sh_sentiment_all.png", "05_sh_sentiment_3y.png"],
    "csi500_h5": ["06_csi500_h5_signal.png"],
}


def seed(source, target):
    if not target.exists():
        with tempfile.TemporaryDirectory(dir=target.parent) as folder:
            staged = Path(folder) / "seed"
            shutil.copytree(source, staged)
            staged.replace(target)
    return target


def hk(offline, work, out):
    from hk_lei import auto_chart_engine as engine
    engine.LIVE_CACHE = seed(ROOT / "hk_lei/data", work / "data")
    engine.AUTO_OUT = out
    result = engine.run_auto_pipeline(do_update=not offline)
    sync = result["sync_info"]
    partial = any(sync.get(k) for k in ("offline_fallback", "partial_fallback", "fx_fallback"))
    readings = {"hk_lei": result["white_latest_val"], "hsi_52w_change": result["blue_latest_val"]}
    dates = {"hk_lei": result["white_latest_date"], "hsi_52w_change": result["blue_latest_obs_date"]}
    return [result["latest_png"]], dates, readings, bool(partial), sync


def global_charts(offline, work, out):
    from global_liquidity import one_click_generate as engine
    raw = seed(ROOT / "global_liquidity/data/raw", work / "raw")
    # Stage downloads so malformed responses cannot destroy the last usable cache.
    staged = out / "raw"
    shutil.copytree(raw, staged)
    engine.RAW = staged
    engine.LIVE_OUT = out
    failures = [] if offline else engine.refresh_all_data()
    data = engine.compute_all_series()
    plt = engine.setup_matplotlib()
    images = [engine.render_chart1(plt, data), engine.render_chart2(plt, data)]
    keys = ("global_liq", "liq_lei1", "liq_lei2", "usyc2y10_yoy", "infl_yoy")
    dates = {key: data[key].index[-1].date().isoformat() for key in keys}
    readings = {key: float(data[key].iloc[-1]) for key in keys}
    if not offline:
        for path in staged.iterdir():
            os.replace(path, raw / path.name)
    return images, dates, readings, bool(failures), {"failed_sources": failures}


def sh(offline, work, out):
    import pandas as pd
    from sh_sentiment import update_sh_sentiment as engine
    seed(ROOT / "sh_sentiment/.sh4052_cache", work / ".sh4052_cache")
    sys.argv = [str(engine.__file__), "--out", str(work)]
    if offline:
        sys.argv.append("--offline")
    detail = engine.main()
    row = pd.read_csv(work / "SH_Sentiment_4052.csv").iloc[-1]
    date = str(row["周五日期"])
    readings = {"sh_sentiment": float(row["SH Sentiment"]), "sh_close": float(row["上证综指收盘"]),
                "hsi_close": float(row["恒生指数收盘"])}
    dates = {"sh_sentiment": date, "sh_close": str(row["上证实际收盘日期"]), "hsi_close": str(row["恒生实际收盘日期"])}
    return [work / "SH_Sentiment_4052.png", work / "SH_Sentiment_4052_3Y.png"], dates, readings, detail.get("fallback", False), detail


def csi500_h5(offline, work, out):
    from csi500_h5 import update_csi500_h5 as engine
    return engine.run_pipeline(offline=offline, work_dir=work, out_dir=out)


def write_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def worker(name, offline, out):
    from PIL import Image
    work = CACHE / name
    work.mkdir(parents=True, exist_ok=True)
    fn = {"hk_lei": hk, "global_liquidity": global_charts, "sh_sentiment": sh, "csi500_h5": csi500_h5}[name]
    images, dates, values, degraded, detail = fn(offline, work, out)
    for src, filename in zip(images, FILES[name], strict=True):
        with Image.open(src) as im:
            if im.format != "PNG":
                raise ValueError(f"Expected a PNG at {src}")
            im.verify()
        shutil.copyfile(src, out / filename)
    write_json(out / "result.json", dict(success=True, degraded=degraded,
               source_mode="offline" if offline else "cached_fallback" if degraded else "online",
               as_of=max(dates.values()), dates=dates, readings=values, detail=detail,
               images=["outputs/latest/" + file for file in FILES[name]]))


def attempt(name, offline):
    with tempfile.TemporaryDirectory(dir=CACHE) as folder:
        out = Path(folder)
        args = [sys.executable, str(Path(__file__).resolve()), "--worker", name, "--stage", folder]
        if offline:
            args.append("--offline")
        proc = subprocess.run(args, timeout=600, capture_output=True, text=True, encoding="utf-8", errors="replace")
        print(proc.stdout, flush=True)
        if proc.stderr:
            print(proc.stderr, file=sys.stderr)
        if proc.returncode:
            raise RuntimeError((proc.stderr or proc.stdout or str(proc.returncode)).strip().splitlines()[-1])
        result = json.loads((out / "result.json").read_text("utf-8"))
        for file in FILES[name]:
            (out / file).replace(LATEST / file)
        return result


@contextmanager
def run_lock():
    with (CACHE / "run.lock").open("a+b") as lock:
        if not lock.tell():
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", choices=FILES)
    parser.add_argument("--all", action="store_true", help="Run weekly macro modules plus daily csi500_h5")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--worker", choices=FILES, help=argparse.SUPPRESS)
    parser.add_argument("--stage", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    os.environ.update(MPLBACKEND="Agg", MPLCONFIGDIR=str(ROOT / ".mplconfig"), PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    if args.worker:
        worker(args.worker, args.offline, args.stage)
        return 0
    CACHE.mkdir(exist_ok=True)
    LATEST.mkdir(parents=True, exist_ok=True)
    selected = [args.only] if args.only else (list(FILES) if args.all else list(WEEKLY_MODULES))
    with run_lock():
        modules = {}
        for name in selected:
            try:
                try:
                    result = attempt(name, args.offline)
                except Exception as exc:
                    if args.offline:
                        raise
                    print(f"{name}: online update failed: {exc}. Retrying from cache.", flush=True)
                    result = attempt(name, True)
                    result.update(degraded=True, source_mode="cached_fallback", error=str(exc))
                modules[name] = result
            except Exception as exc:
                modules[name] = dict(success=False, degraded=False, source_mode="failed", as_of=None,
                                     dates={}, readings={}, images=[], error=str(exc))
                print(f"{name}: {exc}", file=sys.stderr)
        report = dict(run_time_beijing=datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds"),
                      requested_mode="offline" if args.offline else "online", modules=modules,
                      images=[p for module in modules.values() for p in module["images"]])
        write_json(LATEST / "summary.json", report)
        if "csi500_h5" in modules:
            write_json(LATEST / "csi500_h5_summary.json", dict(
                run_time_beijing=report["run_time_beijing"],
                requested_mode=report["requested_mode"],
                **modules["csi500_h5"],
            ))
        return int(any(not module["success"] for module in modules.values()))


if __name__ == "__main__":
    raise SystemExit(main())
