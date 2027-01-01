# 录音转写与智能摘要 API

[GitHub 仓库](https://github.com/lyx7777777487/recording-api) · [完整提交历史](https://github.com/lyx7777777487/recording-api/commits/main/) · [验收步骤](docs/acceptance.md)

客户端上传一段音频后立即拿到录音 ID 和任务 ID。后台模拟语音转写，再调用本地 Ollama 生成一句话摘要、要点和待办。客户端可以轮询，也可以订阅摘要的实时增量。

**转写使用 Mock，摘要使用真实模型。** Mock 每次等待 5–15 秒，有 20% 概率失败，成功时返回固定的中文周会记录。上传不同录音仍会得到同一段转写。模型不可用时，任务会按策略重试或失败，服务不会填入预制摘要。

## 项目导航

| 目的 | 入口 |
| --- | --- |
| 启动服务 | [本机启动脚本](start.sh) · [容器编排](compose.yaml) · [环境变量示例](.env.example) |
| 调试接口 | [HTTP 请求集](api.http) · [OpenAPI 3.1 定义](docs/openapi.json) |
| 复现一次完整处理 | [演示脚本](examples/demo.py) · [静音样本](examples/sample.wav) |
| 阅读实现 | [接口](app/main.py) · [任务队列](app/queue.py) · [后台处理](app/worker.py) · [模型调用](app/llm.py) · [建表 SQL](app/schema.sql) |
| 核对功能 | [验收步骤与测试清单](docs/acceptance.md) · [自动化测试](tests/) |

解压提交包或克隆仓库后，在 `recording-api/` 根目录执行命令。提交包内保留了 Git 历史，可离线执行 `git log --oneline --reverse` 查看提交记录。

## 在本机运行

准备 Python 3.11+（含 venv）、Bash、curl 和 Ollama。本机默认使用已安装的 `qwen3.5:9b`。在仓库根目录运行以下命令。

```bash
./start.sh
```

脚本会创建或复用 `.venv`，安装运行依赖，检测本机 Ollama 并在需要时启动它，然后检查模型、建表并启动 API。首次安装 Python 依赖需要网络。脚本不会自动下载模型。已有其他模型时可执行 `OLLAMA_MODEL=qwen2.5:1.5b ./start.sh`。没有本地模型时可先执行 `ollama pull qwen3.5:9b`，也可使用下方容器方案。

打开 [接口文档](http://127.0.0.1:8000/docs) 或在另一个终端运行演示。

```bash
.venv/bin/python examples/demo.py
```

演示会上传 [0.25 秒静音 WAV](examples/sample.wav)，用相同幂等键重放，查看分页与流式输出，比对最终详情和任务状态，成功后删除本次样本。加 `--keep` 可保留结果。遇到失败时脚本保留数据并打印重试路径。使用 `Ctrl+C` 停止服务。脚本只关闭自己启动的 Ollama。

也可打开 [api.http](api.http) 使用 VS Code REST Client 依次发送请求。先执行名为 `upload` 的请求，后续请求将引用返回值。

### Docker Compose 备选方式

没有本机 Python 或 Ollama 时，使用 Docker Compose v2 及以上版本运行。

```bash
docker compose up --build
```

容器内使用独立的 Ollama 实例和模型卷。首次运行会拉取镜像、安装依赖并下载较小的 `qwen2.5:1.5b`。模型初始化成功后才启动 API。可用 `OLLAMA_MODEL=qwen3.5:9b docker compose up --build` 指定其他型号。模型与数据在 `docker compose down` 后保留。API 仅映射至本机，Ollama 不发布宿主机端口。

### 配置

应用读取环境变量和可选的 `.env`，进程环境变量优先。如需本地配置，可复制 [.env.example](.env.example) 为 `.env`。默认无需复制。要手动启动已有环境，可在 Ollama 就绪后运行 `.venv/bin/python -m uvicorn app.main:app --workers 1`。

| 变量 | 本机默认值 | 说明 |
| --- | --- | --- |
| `OLLAMA_BASE_URL` | `http://127.0.0.1:11434` | Ollama 根地址，服务调用原生 `/api/chat` |
| `OLLAMA_MODEL` | `qwen3.5:9b` | 模型必须支持结构化输出 |
| `LLM_TIMEOUT` | 120 | 单次请求总时限，单位秒，包含冷启动 |
| `DATA_DIR` | `data` | 本地数据库、目录锁和录音所在的专用目录 |
| `CONCURRENCY` | 3 | 同时执行的阶段数，范围 1–16 |
| `ASR_FAILURE_RATE` | 0.2 | 每次转写独立判定，范围 0–1 |
| `MAX_RETRIES` | 3 | 一轮任务共享的自动重试次数，范围 0–3 |
| `RETRY_BASE_SECONDS` | 1 | 退避基数，应用本机配置 |
| `POLL_INTERVAL` | 0.25 | 空队列轮询间隔，单位秒，应用本机配置 |
| `API_PORT` | 8000 | 启动脚本或 Compose 的宿主机端口，例如 `API_PORT=8010 ./start.sh` |

## 接口约定

| 方法与路径 | 行为 |
| --- | --- |
| `POST /v1/recordings` | 接收 multipart 表单的 `file`，新建成功返回 202 |
| `GET /v1/tasks/{task_id}` | 返回当前阶段、执行轮次、重试次数、下次调度时间和最近错误 |
| `GET /v1/recordings?page=1&page_size=20` | 返回 `items`、`total`、`page`、`page_size`，按创建时间倒序，单页 1–100 条 |
| `GET /v1/recordings/{id}` | 返回文件元数据、最新任务状态、转写与结构化摘要。尚未生成的字段为 null |
| `POST /v1/tasks/{task_id}/retry` | 仅 `failed` 可手动重试，成功返回 202，保留原 ID |
| `DELETE /v1/recordings/{id}` | 删除文件、录音和关联任务，成功返回 204 |
| `GET /v1/recordings/{id}/summary/stream` | 以 SSE 订阅已有任务，任务终止后关闭连接 |
| `GET /health` | 检查 API 和后台工作协程是否存活，不触发推理 |

**文件校验**　接受非空的 wav、mp3、m4a、aac，扩展名忽略大小写。按文件实际字节数限制在 50 MiB 以内，含 52,428,800 字节，不计 multipart 边界。原文件名仅作展示，磁盘路径由服务端 UUID 和后缀生成。

**上传幂等**　可选请求头 `Idempotency-Key` 最长 128 个字符。相同键和文件内容返回 200 及原任务的当前状态。相同键对应不同内容返回 409。不传键时每次新建，删除录音会释放对应键。

```bash
curl -F 'file=@examples/sample.wav' -H 'Idempotency-Key: meeting-001' \
  http://127.0.0.1:8000/v1/recordings
```

```json
{"recording_id":"...","task_id":"...","status":"pending"}
```

详情的 `summary` 字段是一个对象。模型的措辞可以变化，例如本机 Qwen 生成的待办包括责任人和时间。

```json
{
  "summary": "录音检索功能推迟到下周三上线，团队先解决长录音上传中断问题。",
  "key_points": ["连续一百次上传成功后才能开放灰度发布"],
  "todos": ["小林周五前补齐断点续传测试", "小陈下周一整理测试报告"]
}
```

**错误约定**　参数、空文件或扩展名错误返回 400，资源不存在返回 404，状态或幂等键冲突返回 409，文件过大返回 413。后台处理失败时，查询本身仍返回 200，通过 `status` 与 `error` 判断处理结果。

```json
{"error":{"code":"not_failed","message":"只有失败的任务可以重试"}}
```

**实时订阅**　将下方 ID 换成上传返回的 `recording_id`。可在转写阶段提前连接。

```bash
curl -N http://127.0.0.1:8000/v1/recordings/RECORDING_ID/summary/stream
```

`status` 报告阶段，`reset` 表示新一轮生成开始，客户端应清空旧片段。`delta` 的 `text` 是模型真实输出的 JSON 文本片段，单个片段可能无法单独解析。以 `done` 中已校验的完整对象为准。`failed` 或 `deleted` 也会结束订阅。中途连接会补发当前轮已生成的前缀，完成后再连接直接返回最终结果。多个订阅共享同一次推理。

## 架构与数据

```mermaid
flowchart LR
    C[客户端] -->|上传或查询| A[FastAPI]
    A -->|分块暂存和改名| F[(本地音频)]
    A -->|录音与任务同事务写入| D[(SQLite WAL)]
    D -->|到期任务| W[asyncio 工作协程 × 3]
    W --> T[Mock ASR]
    T -->|转写和阶段一起提交| D
    W --> L[本地 Ollama]
    L -->|实时增量| S[SSE]
    S --> C
    L --> V[Pydantic 结构校验]
    V -->|结果或失败调度| D
```

- [API 入口](app/main.py) 负责参数、响应和生命周期。文件与 SQLite 使用同步接口，放到线程池执行。HTTP 请求只等待文件落盘和数据库提交。
- [任务队列](app/queue.py) 用短写事务串行完成认领。工作协程在事务外等待模拟转写和模型，默认最多 3 个阶段同时运行。失败退避时释放执行名额。单机的两阶段任务直接复用 SQLite，便于把结果和状态放在一次提交里，也省去独立消息队列。
- [模型适配器](app/llm.py) 传入 JSON Schema，分别约束连接读取与整次推理时限。只有收到正常结束标记，且三字段、元素类型与非空文本均通过校验，才写入结果。断流、超时、模型缺失和非法响应都产生可查询的错误码。
- 日志从创建、认领、重试、恢复到完成和删除都带有 `task_id`，可按 ID 过滤。正常日志不包含文件正文、转写或提示词。

### 表结构

[建表 SQL](app/schema.sql) 在服务启动时自动执行。启用 WAL 和外键，默认数据库文件为 `data/recordings.sqlite3`，音频保存在 `data/audio/`。

| 表 | 主键与约束 | 字段与索引 |
| --- | --- | --- |
| `recordings` | `recording_id` 主键，`storage_name` 与可空的 `idempotency_key` 分别唯一 | 展示名、大小、SHA-256、转写、摘要 JSON、UTC 创建时间。创建时间和 ID 组成倒序索引 |
| `tasks` | `task_id` 主键，`recording_id` 唯一外键，级联删除 | 状态、轮次、已安排重试数、错误码与消息、更新时间。只对非空 `next_run_at` 建索引 |

每条录音对应一个逻辑任务。手动重试将 `run_no` 加一并清空重试计数，因此列表直接查到最新状态。写回结果时匹配任务 ID、轮次和阶段，删除或过期尝试的迟到结果会被丢弃。服务先把待删除文件改名为 `.trash`，提交后再移除。启动时对照数据库恢复未提交的删除，清理遗留的临时文件和无关联的服务生成文件。

### 失败与重启

正常路径为 `pending → transcribing → summarizing → done`。转写或摘要失败后默认按 1、2、4 秒退避，一轮任务共享 3 次额外机会。等待期间保留失败阶段，`next_run_at` 为 Unix 秒时间戳，`error` 说明原因。下一次认领会清空错误，耗尽预算后状态变为 `failed`。手动重试通过同一写事务检查并修改状态，并发请求只有一个能将失败任务重新入队。

| 中断位置 | 重启行为 |
| --- | --- |
| 排队中或退避中 | 保留原调度时间，到期认领 |
| 转写执行中 | 重新执行转写 |
| 摘要执行中 | 复用已提交的转写，从头生成摘要 |
| 已完成或已失败 | 保持终态，失败任务等待手动重试 |

数据目录通过文件锁限制为单进程。启动时，执行中且没有调度时间的任务可安全地重新入队。模型调用与数据库提交跨系统，若模型刚返回进程就退出，恢复后可能再调用一次模型。

## 验证

```bash
python3 -m venv .venv  # Python 3.11+，已有虚拟环境可跳过
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
.venv/bin/ruff check app tests examples
.venv/bin/ruff format --check app tests examples
```

自动化测试用临时数据库和可控的外部调用替身，不需要启动 Ollama。覆盖文件边界、落盘回滚、并发幂等、状态机、指数退避、恢复、超时、非法 JSON 和流式订阅。真实模型联调用 `examples/demo.py`。

要稳定复现手动重试，可用 `ASR_FAILURE_RATE=1 MAX_RETRIES=0 ./start.sh` 启动，上传后等待失败。停止服务，执行 `ASR_FAILURE_RATE=0 ./start.sh`，保留同一数据目录。对原任务发送重试请求，再立即重发一次，预期分别为 202 和 409。

## 已知限制与未完成项

- 按题意使用模拟转写，仅检查扩展名和文件大小，没有解码、音频真实性校验或真实 ASR。模型输出的结构可校验，语义仍需复核。
- 仅支持单机单进程。SSE 历史增量不持久化，服务重启后需重新连接。手动重试保留最新状态，逐次执行历史由日志追踪。
- 文件系统与数据库之间靠改名和启动时检查恢复一致性，无法恢复外部手动删除的音频。框架解析 multipart 时可能先使用系统临时目录，应预留临时磁盘空间。
- 没有鉴权、前端和公网部署。默认仅在本机使用。容器方案需能访问镜像和模型仓库，本次已检查 Compose 配置，Docker Hub 拉取基础镜像超时，未完成容器实跑。
