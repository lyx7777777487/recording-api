# 功能验收

[返回项目说明](../README.md) · [HTTP 请求集](../api.http) · [OpenAPI 定义](openapi.json)

## 运行一次完整流程

在项目根目录开两个终端。本机已有 Ollama 和 `qwen3.5:9b` 时，终端一运行 `./start.sh`。终端二执行以下命令。

```bash
curl -fsS http://127.0.0.1:8000/health
.venv/bin/python examples/demo.py
```

演示使用仓库自带的静音样本。转写使用题目允许的模拟流程，摘要由本机模型实时生成。脚本会核对上传、重放、分页、SSE、任务状态、结果和删除。要在完成后继续查看详情，可追加 `--keep`。

| 观察点 | 预期结果 |
| --- | --- |
| 上传响应 | 返回 202 和 `recording_id`、`task_id`、`pending`，无需等待转写 |
| 同一幂等键重放 | 返回 200 且任务 ID 不变 |
| 处理进度 | 任务依次进入 `transcribing`、`summarizing`，失败时可查询错误与重试次数 |
| 摘要完成 | SSE 的 `done` 与详情中的 `summary` 一致，包含一句话摘要、要点数组和待办数组 |
| 删除 | 返回 204，继续查询原任务返回 404 |

也可将 [OpenAPI 文件](openapi.json) 导入支持 OpenAPI 3.1 的调试工具，将服务地址设为 `http://127.0.0.1:8000`。上传请求选择 multipart 表单，字段名为 `file`，文件选用 [sample.wav](../examples/sample.wav)。

## 验证异常和恢复

- **重复手动重试**　用 `ASR_FAILURE_RATE=1 MAX_RETRIES=0 ./start.sh` 启动，发送 [上传请求](../api.http) 并等待任务失败。停止后以 `ASR_FAILURE_RATE=0 ./start.sh` 重新启动。对同一任务连续发送两次重试请求，第一次返回 202，第二次返回 409。
- **重启恢复**　在转写阶段停止服务，保留原数据目录再启动。使用原任务 ID 查询，任务会继续处理。中断发生在摘要阶段时，应保留已提交的转写文本。
- **文件和参数边界**　上传空文件、使用不支持的扩展名或请求 `page_size=101` 均应返回 400。恰好 50 MiB 的文件可上传，多一个字节返回 413。边界文件由测试临时生成。

## 自动化测试

在已完成本机启动环境初始化的项目根目录运行。自动化用例使用临时 SQLite 数据库和可控的外部调用替身，执行时不需要模型。

```bash
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

| 测试文件 | 用例数 | 核心检查 |
| --- | ---: | --- |
| [test_api.py](../tests/test_api.py) | 16 | 上传返回、错误结构、分页、幂等、重试、删除与接口定义 |
| [test_llm.py](../tests/test_llm.py) | 17 | 增量解析、超时、异常断流、非法 JSON 与字段类型 |
| [test_worker.py](../tests/test_worker.py) | 5 | 转写随机边界、指数退避、并发限制和中断恢复 |
| [test_queue.py](../tests/test_queue.py) | 3 | 互斥认领、持久化调度和过期写回 |
| [test_storage.py](../tests/test_storage.py) | 3 | 并发去重、异常回滚和遗留文件清理 |
| [test_stream.py](../tests/test_stream.py) | 1 | 中途订阅、重试清空旧增量和断开清理 |
| **合计** | **45** | |

本机使用 Python 3.13 和 Ollama `qwen3.5:9b` 完成过端到端联调，模拟转写后得到 3 条要点和 2 条待办。模型措辞可能变化，验收时以字段结构和内容是否符合原文为准。
