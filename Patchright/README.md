# Patchright EPO 下载方案

这个目录是一个独立的 Patchright 试验方案，不改主流程。脚本会复用项目里已经写好的 CSV 读取、EPO 文档选择、PDF 校验命名、SQLite 状态库和 manifest 写入逻辑，只把浏览器层从 Playwright 换成 Patchright。

> 注意：EPO Register 有防护和访问限制。这个方案只建议小批量、人工辅助验证；如果页面出现 Cloudflare、登录、限流或 Register 拒绝标记，脚本会记录状态并停止/跳过，不做并发和高速请求。

## 0. 进入项目并激活环境

```bash
cd /Users/Admin/Desktop/project/work/ouzhou-data
```

后续命令直接使用项目虚拟环境里的 `.venv/bin/python` 和 `.venv/bin/patchright`，避免误用系统 Python。

## 1. 安装 Patchright

```bash
.venv/bin/python -m pip install patchright
.venv/bin/patchright install chrome
```

如果本机已经有 Google Chrome，也可以只运行 `.venv/bin/python -m pip install patchright`。脚本默认使用 `--channel chrome`，符合 Patchright 推荐的持久 Chrome 上下文配置。

## 2. 先跑 1 条验证

```bash
.venv/bin/python -u Patchright/patchright_downloader.py \
  --input data/数据.csv \
  --out PDF \
  --state 结果/patchright_state_run.sqlite \
  --manifest 结果/patchright_manifest_run.jsonl \
  --profile-dir 结果/patchright-profile \
  --channel chrome \
  --max-records 1 \
  --max-requests-per-minute 6 \
  --min-delay-seconds 4 \
  --max-delay-seconds 12 \
  --task-timeout-seconds 120 \
  --enter-timeout-seconds 10 \
  --max-blocked-restarts 3 \
  --restart-cooldown-seconds 30 \
  --restart-strategy process
```

确认 `PDF/` 里出现文件、`data/数据.csv` 的 `是否下载` 列被标记后，再跑 5 条或更多。

## 3. 跑 5 条小批量

```bash
.venv/bin/python -u Patchright/patchright_downloader.py \
  --input data/数据.csv \
  --out PDF \
  --state 结果/patchright_state_run.sqlite \
  --manifest 结果/patchright_manifest_run.jsonl \
  --profile-dir 结果/patchright-profile \
  --channel chrome \
  --max-records 5 \
  --max-requests-per-minute 6 \
  --min-delay-seconds 4 \
  --max-delay-seconds 12 \
  --task-timeout-seconds 120 \
  --enter-timeout-seconds 10 \
  --max-blocked-restarts 3 \
  --restart-cooldown-seconds 30 \
  --restart-strategy process
```

运行后会打开 Patchright 控制的 Chrome。先在浏览器里人工完成必要验证或登录；可以回到终端按 Enter，也可以不操作，10 秒后会自动继续。脚本会逐条打开 doclist，选择标题中匹配 grant/refuse 的决定文档，下载 PDF，校验 `%PDF-` 文件头，按每 100 条归档到 `PDF/` 下的子文件夹。

成功下载后的行为：

- PDF 每 100 条归档一次：`PDF/1-100/`、`PDF/101-200/`、`PDF/201-300/`
- PDF 命名为 `CSV数据行号_EP号.pdf`，例如 CSV 第 8 条会命名为 `PDF/1-100/8_EP10844956.pdf`
- 如果同一个 EP 号下同时出现 `Examining Division` 和 `examining division` 两份相似决定文档，只下载小写 `examining division` 的那份
- 如果仍有多份需要下载的候选，会加后缀避免覆盖，例如 `1_EP10845057_1.pdf`、`1_EP10845057_2.pdf`
- 输入 CSV 会自动新增 `是否下载` 列
- 对应 `ep_register_id` 下载成功后，该列会标记为 `已下载`
- 输入 CSV 会自动新增 `报错原因` 列；如果某条失败，会写入失败原因，成功下载会清空该列

## 4. 断点续跑 50 条

```bash
.venv/bin/python -u Patchright/patchright_downloader.py \
  --input data/数据.csv \
  --out PDF \
  --state 结果/patchright_state_run.sqlite \
  --manifest 结果/patchright_manifest_run.jsonl \
  --profile-dir 结果/patchright-profile \
  --channel chrome \
  --max-records 50 \
  --max-requests-per-minute 6 \
  --min-delay-seconds 4 \
  --max-delay-seconds 12 \
  --task-timeout-seconds 120 \
  --enter-timeout-seconds 10 \
  --max-blocked-restarts 3 \
  --restart-cooldown-seconds 30 \
  --restart-strategy process
```

`--resume` 默认开启，会跳过 SQLite 中已经是 `downloaded`、`not_found`、`ambiguous`、`skipped` 的记录；也会跳过 CSV 里 `是否下载=已下载` 的记录。

启动或重新打开浏览器时，脚本会等待 `--enter-timeout-seconds`，默认 10 秒；你不按 Enter 也会自动继续。如果单条任务卡住超过 `--task-timeout-seconds`，默认 120 秒，脚本会把这一条写入 `报错原因`，然后按 `--restart-strategy process` 重启整个 Python 进程。重启前会写一个一次性跳过标记，新进程会跳过当前卡住 EP 一次并继续后面的记录，避免反复卡在同一条；该条在 SQLite 中记为 `retry`，以后补跑仍可再次处理。如果页面明确返回 Cloudflare、登录或 Register protection，脚本会先按 `--restart-cooldown-seconds` 等待再做同样的进程级重启；连续超过 `--max-blocked-restarts` 次才停止。

如果之前用旧逻辑跑过并留下 `ambiguous` 记录，换一个新的 state/manifest 文件名重新跑，例如：

```bash
.venv/bin/python -u Patchright/patchright_downloader.py \
  --input data/数据.csv \
  --out PDF \
  --state 结果/patchright_state_fresh.sqlite \
  --manifest 结果/patchright_manifest_fresh.jsonl \
  --profile-dir 结果/patchright-profile \
  --channel chrome \
  --max-records 5 \
  --max-requests-per-minute 6 \
  --min-delay-seconds 4 \
  --max-delay-seconds 12 \
  --task-timeout-seconds 120 \
  --enter-timeout-seconds 10 \
  --max-blocked-restarts 3 \
  --restart-cooldown-seconds 30 \
  --restart-strategy process
```

## 5. 如果只能用 Patchright 自带 Chromium

```bash
.venv/bin/patchright install chromium

.venv/bin/python -u Patchright/patchright_downloader.py \
  --input data/数据.csv \
  --out PDF \
  --state 结果/patchright_state_run.sqlite \
  --manifest 结果/patchright_manifest_run.jsonl \
  --profile-dir 结果/patchright-profile \
  --channel chromium \
  --max-records 5
```

优先推荐 Chrome；Chromium 作为备用验证。

## 6. 跑 Patchright 方案单测

```bash
.venv/bin/python -m unittest Patchright/test_patchright_downloader.py -v
```

## 输出文件

- `PDF/1-100/*.pdf`、`PDF/101-200/*.pdf` 等：下载并重命名后的决定类 PDF
- `data/数据.csv`：Patchright 成功下载后会在 `是否下载` 列标记 `已下载`；失败会在 `报错原因` 列记录原因
- `结果/patchright_state.sqlite`：Patchright 方案单独使用的断点状态库
- `结果/patchright_manifest.jsonl`：Patchright 方案下载 manifest
- `结果/patchright-profile/`：Patchright 持久浏览器用户目录

## 实现入口

- `Patchright/patchright_downloader.py`
- `Patchright/test_patchright_downloader.py`
