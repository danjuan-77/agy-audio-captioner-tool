# AGY Audio Captioner Tool

把这个仓库和标注需求交给你的 Agent。它可以按 [AGENTS.md](AGENTS.md) 检查环境，把音频整理成输入清单，先试一包，再启动和续跑标注。

## 交给 Agent

> 在这台 Linux 机器上，用本仓库处理 `/path/to/audio/` 下的 WAV 和 FLAC。逐字转写到 `text`，用一句英文描述主要声音和背景声到 `caption`。结果写到 `/path/to/labels/results.jsonl`。先试跑 5 条，结果校验通过后继续，支持断点续跑。已有 AGY 登录就复用，需要交互登录时叫我。

给出**音频目录或清单、希望标什么、结果写到哪**就可以开始。Agent 根据需求准备每条音频的 Prompt 和本轮的 JSON Schema。已有标签集、示例或抽样范围也可以一并给它。

## 为什么用 AGY

Gemini 4 能直接听音频，适合转写、声音描述和事件标注。批量任务遇到 API 容量紧张、请求频繁报错时，可以通过官方 Antigravity CLI (`agy`) 使用订阅额度。Google AI Ultra 20× 档提供更高的 Antigravity 使用额度，网络稳定时可以并行处理多包音频。直接使用官方登录和 CLI，省去第三方反代和向中间服务转交登录凭据。额度和模型可用性见 [Google AI Ultra 权益](https://support.google.com/googleone/answer/16286513)。

开发时也可以用同一套方法让 Gemini 辅助听测，比如听一条音频核对它有没有咳嗽、比较两段音频的背景声，或抽查一组标签。只处理几条时，可直接按 [完整音频标注教程](docs/agy-audio-caption-tutorial.md) 发一次请求。

## 工作原理

外层 Agent 把你的需求整理成每条音频的 Prompt 和本轮的 Schema。`run.py` 每包启动一次非交互 `agy` 请求，并加载专门做音频标注的 [`lean-read`](lean-read.md)。它关闭自定义配置继承并排除默认组件，显式声明两个工具：`read_file` 读取音频并交给 Gemini，`finish` 提交结构化结果。任务规则通过输入清单传入，所以同一套配置可以用于转写、事件标注和听测。

Runner 按 Schema 和包内 ID 校验结果，再映射回源 ID、写入 JSONL。重跑时按成功 ID 跳过。每批最多 5,000 条，批末清理本地会话状态。

批跑时用中性音频路径，避免源文件名或目录名提示标签。一次请求可装多条音频，分摊固定的 Prompt 和启动开销。扩量前用同一批样本对照单条和多条的标注质量。见 [路径盲化和打包验证](docs/operations.md#路径盲化和打包验证)。

## 安装

1. **准备工具。** 在执行标注的 Linux 机器上确认 `python3 --version` 为 3.10 或更新，`git --version` 和 `agy --version` 都可运行。缺少 `agy` 时，按 [Antigravity 官方安装说明](https://antigravity.google/docs/cli-getting-started/) 运行 Linux 安装命令 `curl -fsSL https://antigravity.google/cli/install.sh | bash`。如果当前终端找不到新装的 `agy`，执行 `export PATH="$HOME/.local/bin:$PATH"` 后再检查版本。
2. **准备登录。** 有可用的 AGY 文件登录时直接复用。首次在 Linux 终端准备文件登录时运行 `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 agy`，按界面指引完成登录。使用独立 profile 时，运行 `run.py` 加 `--agy-home <已登录的 HOME>`。详见 [运行与排障](docs/operations.md)。
3. **安装 Runner 依赖。** 在仓库根目录执行以下命令。`--help` 能列出选项即完成这一步。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python run.py --help
```

## 用 5 条示例验证安装

以下命令从仓库根目录运行，生成 5 条合成音频和对应清单，再发一包标注请求。

```bash
.venv/bin/python examples/audio-caption/make_demo.py
.venv/bin/python run.py \
  --input examples/audio-caption/generated/input.jsonl \
  --schema examples/audio-caption/schema.json \
  --output examples/audio-caption/generated/results.jsonl \
  --limit 5
```

确认 `results.jsonl` 有 5 条 `status: ok`。重跑同一条 `run.py` 命令应显示 `pending: 0`。

## 接入自己的数据

输入为 UTF-8 JSONL，每行提供唯一且稳定的 `id`、音频路径和本条指令。相对音频路径以输入清单所在目录为准。

```jsonl
{"id":"clip-001","audio_path":"audio/001.wav","prompt":"逐字转写到 text，在 caption 中用一句英文描述背景声。"}
```

以 [caption Schema](examples/audio-caption/schema.json) 为起点。顶层保留 `results` 数组，数组每项都须有字符串 `id`。使用者定义其余字段。输出每行用源 ID，`result` 保存经校验的任务字段。

```jsonl
{"id":"clip-001","status":"ok","result":{"text":"你好","caption":"One speaker talks over a steady hum."}}
```

先加 `--dry-run` 查看剩余量，再用 `--limit 5` 验一包。正式跑去掉限制。默认每包 5 条、8 个并发请求、300 秒超时，分别由 `--pack-size`、`--workers`、`--timeout` 调整。

五小时额度用完时，Runner 等到刷新后 3 分钟自动续跑。周额度用完时保存进度，以退出码 `75` 退出。详见 [额度处理、5,000 条切批和排障](docs/operations.md)。
