"""上传随附的静音样本，实时显示摘要。默认只清理本次示例创建的录音。"""

import argparse
import json
import time
from pathlib import Path
from uuid import uuid4

import httpx


def run(client: httpx.Client, keep: bool) -> None:
    client.get("/health").raise_for_status()
    sample = Path(__file__).with_name("sample.wav")
    headers = {"Idempotency-Key": uuid4().hex}
    files = {"file": (sample.name, sample.read_bytes(), "audio/wav")}
    start = time.monotonic()
    response = client.post("/v1/recordings", headers=headers, files=files).raise_for_status()
    receipt = response.json()
    print(f"上传返回 {response.status_code}，耗时 {time.monotonic() - start:.3f} 秒", receipt)
    assert response.status_code == 202 and receipt["status"] == "pending"
    url = f"/v1/recordings/{receipt['recording_id']}"
    task = f"/v1/tasks/{receipt['task_id']}"
    replay = client.post("/v1/recordings", headers=headers, files=files).raise_for_status()
    assert replay.status_code == 200 and replay.json()["task_id"] == receipt["task_id"]
    page = client.get("/v1/recordings?page=1&page_size=5").raise_for_status().json()
    assert page["total"] >= 1

    final = None
    with client.stream("GET", url + "/summary/stream") as stream:
        stream.raise_for_status()
        for line in stream.iter_lines():
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: "):
                data = json.loads(line[6:])
                if name == "delta":
                    print(data["text"], end="", flush=True)
                elif name == "done":
                    final = data
                elif name == "failed":
                    raise SystemExit(f"\n任务失败 {data}，排查后可 POST {task}/retry")
                elif name == "reset":
                    print("\n开始生成摘要", flush=True)
                elif name == "status":
                    print(data["status"], flush=True)

    detail = client.get(url).raise_for_status().json()
    status = client.get(task).raise_for_status().json()["status"]
    assert status == "done"
    assert detail["transcript"] and final and final == detail["summary"]
    print(f"\n总耗时 {time.monotonic() - start:.1f} 秒，流式结果与详情一致。")
    print("转写内容", detail["transcript"])
    print("最终摘要", json.dumps(final, indent=2, ensure_ascii=False))
    if not keep:
        deletion = client.delete(url).raise_for_status()
        missing = client.get(task)
        assert deletion.status_code == 204 and missing.status_code == 404
        print("已清理示例录音与关联任务。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--keep", action="store_true", help="成功后保留录音与结果")
    args = parser.parse_args()
    with httpx.Client(base_url=args.base_url, timeout=30, trust_env=False) as client:
        run(client, args.keep)
