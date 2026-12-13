# 用 AGY 生成音频 caption

用 Antigravity CLI（`agy`）读取本地音频，为每段返回转写、声音描述、感知年龄段和感知性别表达。跟着下文可以手动发一次请求、查看工具调用和结构化结果，然后把相同的标注任务交给批跑工具。以下命令使用 Bash，需已安装并登录 AGY，并装有 Git 和 FFmpeg。

## 1. 建立独立运行目录

在你想存放实验的目录下运行。这个目录单独建一个 Git 根目录，作为 AGY 的工作目录。

```bash
mkdir -p agy-caption-demo
cd agy-caption-demo
git init -q
mkdir -p .agents/agents audio

# 用一秒钟的合成音验证无语音时的输出。跑真实样本时可换成自己的音频。
ffmpeg -hide_banner -loglevel error -n \
  -f lavfi -i 'sine=frequency=440:sample_rate=16000:duration=1' \
  -ac 1 -c:a pcm_s16le audio/c1.wav
```

## 2. 配置精简 Agent

将以下内容保存为 `.agents/agents/lean-read.md`，文件到第二个 `---` 为止。

```yaml
---
name: lean-read
description: Minimal agent with file reading
mainAgent: true
subagent: false
inheritCustomizations: false
excludeDefaultComponents: true
tools:
  - read_file
  - finish
---
```

- `mainAgent: true` 和 `subagent: false` 把它定义为 CLI 可选用的主 Agent。
- `inheritCustomizations: false` 和 `excludeDefaultComponents: true` 用于控制继承的自定义配置和默认组件。在 AGY 1.5.28 的实际请求中，这组配置配合空正文使 `systemInstruction` 没有额外文本，也未观察到 skill 列表或项目规则正文。
- `read_file` 负责读音频。使用 `--json-schema` 时也要声明 `finish`，给 AGY 的结构化输出流程提供结束工具。AGY 还会声明内置的 `manage_task`。

## 3. 写入 settings.json 和 schema.json

把下面的示例保存为 `settings.json`。将 `/home/you/agy-caption-demo/audio` 换成你本机 `audio/` 的绝对路径，保留末尾的 `/**`。

```json
{
  "allowNonWorkspaceAccess": false,
  "disableSlashCommands": true,
  "permissions": {
    "allow": ["read_file(/home/you/agy-caption-demo/audio/**)"]
  }
}
```

`allowNonWorkspaceAccess: false` 将读取限定在工作区。此例的自动授权规则只覆盖 `audio/` 下的 `read_file`。批量任务可以将音频暂存到这里，并用 `c1.wav` 这类中性文件名，避免文件名把年龄或性别标签泄漏给模型。

保存下面的内容为 `schema.json`，它定义输出字段和取值。

```json
{
  "type": "object",
  "required": ["results"],
  "properties": {
    "results": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["id", "age", "gender", "text", "caption"],
        "properties": {
          "id": {"type": "string"},
          "age": {"type": "string", "enum": ["child", "teen", "adult", "older_adult", "unknown"]},
          "gender": {"type": "string", "enum": ["feminine_sounding", "masculine_sounding", "unknown"]},
          "text": {"type": "string"},
          "caption": {"type": "string"}
        }
      }
    }
  }
}
```

`age` 和 `gender` 只表示对声音的主观感知。无语音、多人难以区分或听不准时填 `unknown`。`text` 是原语言逐字转写，无可懂语音时填空字符串。`caption` 用一句话描述听到的声音和背景。

## 4. 写 Prompt 并运行

复制下面的 Prompt，把示例中的 `path` 换成音频的绝对路径。每包只需替换最后的样本列表，`id` 用于将结果对回音频。

```text
Call read_file with the exact absolute path for each input. If any read fails, report the failure without fabricating labels.
Return one raw JSON object with a results array, with one item per input id in order. Do not add Markdown fences, commentary, or a second copy.
For each item, use:
- id: the supplied id.
- age: perceived age group of the main voice (child, teen, adult, older_adult, or unknown).
- gender: perceived vocal presentation (feminine_sounding, masculine_sounding, or unknown).
- text: verbatim transcription in the original language. Use "" when there is no intelligible speech.
- caption: one short English sentence describing audible content and background sounds.

Use unknown for both age and gender if there is no clear main speaker.
Do not infer the actual age or gender identity of any speaker.
Do not invent words, speakers, or sound sources.

Audio inputs (JSON):
[{"id": "c1", "path": "/home/you/agy-caption-demo/audio/c1.wav"}]
```

运行下面的命令时，把 `-p` 后单引号内的占位文字换成上面的完整 Prompt。

```bash
agy --agent lean-read \
  --model gemini-4-neon-low \
  --settings "$PWD/settings.json" \
  --json-schema "$PWD/schema.json" \
  --output-format stream-json \
  --disable-slash-commands \
  --print-timeout 300s \
  -p '粘贴上面的完整 Prompt' > events.jsonl 2> agy.stderr.log
```

| 参数 | 用途 |
|---|---|
| `--agent lean-read` | 加载工作目录下的精简 Agent。 |
| `--model gemini-4-neon-low` | 指定模型。可先用 `agy models` 查账号可用的模型。 |
| `--settings` | 加载本次调用的读取权限等会话设置。 |
| `--json-schema` | 指定最终结果的 JSON Schema。精简 Agent 的工具列表需包含 `finish`。 |
| `--output-format stream-json` | 输出逐行 JSON 事件，最后的 `result` 事件包含结果。 |
| `--disable-slash-commands` | 在非交互模式关闭 slash command 和 skill 展开。 |
| `--print-timeout 300s` | 给本包设置 300 秒超时。 |
| `-p` | 非交互执行一轮，将 Prompt 和样本路径传给 AGY。 |

AGY 先把 Prompt 和路径交给模型，模型调用 `read_file` 后，AGY 再把音频随工具返回交给模型。

## 5. 提取结果并验证

打开 `events.jsonl`，找到最后一条 `event` 为 `result` 的记录。确认 `result.status` 是 `SUCCESS`，再取出 `result.response` 中的 JSON 文本。解码后的合成音示例结果如下，`caption` 的措辞可以变化。

```json
{
  "results": [
    {
      "id": "c1",
      "age": "unknown",
      "gender": "unknown",
      "text": "",
      "caption": "A steady high-pitched tone sounds briefly."
    }
  ]
}
```

1. 确认每条输入音频都有成功的 `read_file` 事件。读取失败时核对音频的绝对路径和 `settings.json` 的权限规则。
2. 确认 `response` 只有一个完整 JSON 对象，`results` 的 ID 与输入一一对应，字段符合 `schema.json`。如果出现多个拼接的对象，先检查 Agent 是否声明了 `finish`。
3. 对真实数据抽听核对转写和描述，校验通过后再保存结果。结果缺失时查看 `agy.stderr.log` 和最后一条 `result` 事件。

## 6. 扩展到批量数据

自己封装 `agy` 时，可以在中性的工作目录里把真实音频链接成 `c1.wav`，然后在请求的 `path` 中填写链接的绝对路径。

```bash
source_audio=/path/to/source.wav
pack_dir=$(mktemp -d "$PWD/audio/pack-XXXXXXXX")
ln -s -- "$source_audio" "$pack_dir/c1.wav"
printf '%s\n' "$pack_dir/c1.wav"
```

源路径留在调用侧。请求结束后回收本包临时目录。软链接的读取权限和路径盲化范围见 [路径盲化和打包验证](operations.md#路径盲化和打包验证)。仓库自带的 Runner 会自动为每条音频创建中性文件名的临时副本。

手动验证通过后，可以用仓库里的 `run.py` 跑同一套标注。把第 3 节的 Schema 保存为 `schema.json`，将第 4 节的字段要求写入每条音频自己的 `prompt`。Runner 准备 `read_file` 指示、音频路径和包内 ID，并将结果映射回源 ID。

```jsonl
{"id":"clip-001","audio_path":"audio/001.wav","prompt":"逐字转写到 text，听不清则留空。用一句英文在 caption 描述声音。按 Schema 给出主说话人的感知年龄段 age 和感知性别表达 gender，无明确主说话人或无法判断时填 unknown。"}
```

按 [README](../README.md) 安装依赖。从仓库根目录运行下面的命令，换成自己的输入清单和 Schema 路径。先验一包，结果符合预期后去掉 `--limit 5` 续跑。

```bash
.venv/bin/python run.py \
  --input /path/to/input.jsonl \
  --schema /path/to/schema.json \
  --output /path/to/results.jsonl \
  --pack-size 5 --workers 8 --timeout 300 --limit 5
```

一次独立 AGY 请求可处理一包音频，摊薄固定的 Prompt token 和启动开销。并发数按请求计，落盘和续跑按源 ID 计。先对照单条和多条的标注质量，再用正式环境测目标并发。例如，每包 5 条、8 并发时，一轮满包需要 40 条。批跑的登录配置、失败拆包和断点续跑见 [运行与排障](operations.md)。

## 7. 每批最多 5,000 条，结束后清理 AGY 本地状态

高并发下，新 AGY 进程会反复扫描共享盘上累积的会话状态，请求可能迟迟不出首事件，超时后又触发拆包。把临时状态放到计算节点本地盘，并在批次结束时回收，可以减少这类启动开销。切批原因和清理范围见 [运行与排障](operations.md#状态和结果)。

1. **开批时建本地目录。** 每批最多取 5,000 条待处理样本，在计算节点的本地 `/tmp` 下创建专用临时目录。沿用已有登录，把本批 AGY 子进程的 `HOME` 以及 `XDG_CONFIG_HOME`、`XDG_DATA_HOME`、`XDG_CACHE_HOME`、`XDG_STATE_HOME` 都放到该目录下。
2. **正常落盘。** 源音频留在原处。Runner 逐包校验结果并按源 ID 追加到 `--output` 指定的文件。
3. **等本批进程退出再清理。** 移除 Runner 为本批创建的临时目录，其中包含会话、索引和缓存等运行状态。下一批新建目录，再按成功 ID 续跑。日志用 `AGY batch state cleared` 确认清理。

5,000 是**单批输入条数上限**。以每包 5 条计算，满批约 1,000 个 AGY 请求。批次不足 5,000 条，或者遇到报错走正常退出流程，Runner 也会清理该批目录。自己封装 AGY 时，可以照这个生命周期做。切批依据、清理范围和续跑见 [运行与排障](operations.md#状态和结果)，五小时自动等待和周额度退出见 [额度自动处理](operations.md#额度自动处理)。
