# Macro Charts Hub

从港股成交广度、全球货币供应和上证综指成分股生成五张 PNG。总入口在 Linux 和 Windows 上均无头运行，使用 Python 3.11 或更新版本。

## 首次安装

在仓库根目录执行。Debian / Ubuntu 云电脑先装中文字体，再建环境。

```bash
sudo apt-get update && sudo apt-get install -y fonts-noto-cjk
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Windows PowerShell 可用 `py -3 -m venv .venv` 创建环境，再执行 `.\.venv\Scripts\python -m pip install -r requirements.txt`。下列命令中的 `python` 均指该虚拟环境的解释器。

## 出图

```bash
python run_all.py
python run_all.py --offline
python run_all.py --only hk_lei
```

默认依次更新三个模块。离线模式从本地缓存重画。单模块可选 `hk_lei`、`global_liquidity` 或 `sh_sentiment`，可与 `--offline` 合用。首次运行从仓库自带底表初始化 `.runtime/`，后续运行在该目录增量更新。保留此目录即可跨周复用。全程无需 API 密钥。

| outputs/latest/ 下的文件 | 内容 |
| --- | --- |
| 01_hk_lei.png | 恒生指数与港股领先指标 |
| 02_global_liquidity_lei.png | 全球流动性与两个领先指标 |
| 03_global_liquidity_yc_infl.png | 全球流动性、美债利差与通胀预期 |
| 04_sh_sentiment_all.png | 上证情绪 40/52 全历史 |
| 05_sh_sentiment_3y.png | 上证情绪近三年 |

## 周日报送

每周日运行前执行 `git pull --ff-only`，再运行 `.venv/bin/python run_all.py`。读取本轮 `outputs/latest/summary.json`，按 `images` 数组发送文件。图片路径相对于仓库根目录。每个模块的 `dates` 和 `readings` 一一对应，月度指标按观察月而非发图日期标注。`as_of` 是该模块各读数中最晚的观察日期。沪市周指标以北京时间周五 16:10 为本周截止。

`success` 表示本轮出图成功，`source_mode` 区分正常联网模式、主动离线和异常回退。部分数据源沿用缓存时 `degraded` 为真。联网任务超过 10 分钟或失败时，总入口会尝试离线重画并继续其他模块。遇到彻底失败的模块，汇总会列出错误，程序在完成其余模块后返回非零。单模块运行的汇总只包含选中模块。发送程序只读取本轮清单，避免误发上次保留的文件。

港股面板保留日期、代码、收盘价、复权收盘价和成交量。维护者可用 `python tools/trim_panel.py 原始面板.npz 新面板.npz` 无损生成精简底库。

