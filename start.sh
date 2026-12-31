#!/usr/bin/env bash
# 本机启动。只管理这次脚本启动的 Ollama，保留用户已有的服务。
set -euo pipefail
cd "$(dirname "$0")"

if [[ ! -x .venv/bin/python ]]; then
    for exe in python3 python python3.13 python3.12 python3.11; do
        if "$exe" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
            "$exe" -m venv .venv
            break
        fi
    done
fi
if [[ ! -x .venv/bin/python ]]; then
    echo '需要 Python 3.11 或更高版本。' >&2
    exit 1
fi

py=.venv/bin/python
"$py" -m pip install -q --disable-pip-version-check -r requirements.txt
url=$("$py" -c 'from app.config import Settings; print(Settings().ollama_base_url)')
model=$("$py" -c 'from app.config import Settings; print(Settings().ollama_model)')
export OLLAMA_HOST="${url}"
if ! command -v ollama >/dev/null; then
    echo '请先安装 Ollama，或使用 README 中的 Docker Compose 方式。' >&2
    exit 1
fi

available() { curl -fsS --noproxy '*' --max-time 2 "${url%/}/api/version" >/dev/null 2>&1; }
if ! available; then
    if [[ "${url}" != http://127.0.0.1:* && "${url}" != http://localhost:* ]]; then
        echo "无法连接 ${url}，请先启动配置的 Ollama。" >&2
        exit 1
    fi
    OLLAMA_NO_CLOUD=1 ollama serve >.venv/ollama.log 2>&1 &
    server=$!
    trap 'kill "$server" 2>/dev/null || true; wait "$server" 2>/dev/null || true' EXIT
    for i in {1..30}; do
        if available; then break; fi
        sleep 0.5
    done
    if ! available; then
        echo 'Ollama 启动失败，请查看 .venv/ollama.log。' >&2
        exit 1
    fi
fi
if ! ollama show "${model}" >/dev/null; then
    echo "未找到 ${model}。可用 OLLAMA_MODEL 指定已有模型，或执行 ollama pull ${model}。" >&2
    exit 1
fi

echo "使用 ${model}，接口文档 http://127.0.0.1:${API_PORT:-8000}/docs"
"$py" -m uvicorn app.main:app --host 127.0.0.1 --port "${API_PORT:-8000}" --workers 1
