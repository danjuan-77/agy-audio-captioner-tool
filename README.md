# AGY Audio Captioner Tool

用本机 Antigravity CLI（`agy`）批量标注音频。每行输入自带音频路径和 Prompt，一轮共用一份输出 Schema。示例生成音频转写和 caption，也可以换成 NV 标签等其他字段。

想手动跑通一条、查看 AGY 事件，或把调用接进自己的脚本，可以从 [完整音频标注教程](docs/agy-audio-caption-tutorial.md) 开始。下面的快速上手使用仓库里的批跑工具。

## 五条快速上手

环境需要 Python 3.10+、Git、可运行的 `agy` 和 AGY 的文件登录状态。以下命令从仓库根目录运行。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python examples/audio-caption/make_demo.py
.venv/bin/python run.py \
  --input examples/audio-caption/generated/input.jsonl \
  --schema examples/audio-caption/schema.json \
  --output examples/audio-caption/generated/results.jsonl \
  --limit 5
```

示例会生成五个短音频。成功后，重跑同一命令会显示 `pending: 0`。如果登录状态保存在另一个目录，给命令加 `--agy-home <已登录的 HOME>`。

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

登录与权限、5,000 条切批、续跑和错误处理都在 [运行与排障](docs/operations.md)。
