import json
import os
import time
from abc import ABC, abstractmethod
from typing import Any, Dict

import httpx

RETRYABLE_HTTP_STATUS_CODES = frozenset({429, 502, 503, 504})

RESULT_KEYS = (
    "video_url",
    "output_url",
    "result_url",
    "download_url",
    "url",
)


def normalize_job_status(raw: Any) -> Dict[str, Any]:
    data = raw if isinstance(raw, dict) else {"status": str(raw)}
    state = str(
        data.get("status")
        or data.get("state")
        or data.get("job_status")
        or "queued"
    ).lower()

    if state in {"succeeded", "success", "completed", "complete", "done", "finished"}:
        status = "completed"
        progress = 100.0
    elif state in {"failed", "error", "cancelled", "canceled", "rejected"}:
        status = "failed"
        progress = data.get("progress") or 0.0
    elif state in {"running", "processing", "in_progress", "in-progress", "generating"}:
        status = "running"
        progress = float(data.get("progress") or 50.0)
    else:
        status = "queued"
        progress = float(data.get("progress") or 0.0)

    result_url = None
    for key in RESULT_KEYS:
        value = data.get(key)
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            result_url = value
            break
    if result_url is None:
        for container in ("output", "result", "data", "content"):
            nested = data.get(container)
            if isinstance(nested, dict):
                for key in RESULT_KEYS:
                    value = nested.get(key)
                    if isinstance(value, str) and value.startswith(("http://", "https://")):
                        result_url = value
                        break
                if result_url is None and isinstance(nested.get("video"), dict):
                    value = nested["video"].get("url")
                    if isinstance(value, str) and value.startswith(("http://", "https://")):
                        result_url = value
            if result_url:
                break

    error = data.get("error_message") or data.get("error") or data.get("fail_reason")
    if isinstance(error, dict):
        error = error.get("message") or str(error)

    return {
        "status": status,
        "progress": float(progress),
        "result_url": result_url,
        "error_message": str(error) if error else None,
    }


class BaseVideoAdapter(ABC):
    default_base_url = ""

    def __init__(self, credential: Dict[str, Any]):
        self.api_key = credential["api_key"]
        self.base_url = (credential.get("base_url_override") or self.default_base_url).rstrip("/")
        self.extra_config = json.loads(credential.get("extra_config_json") or "{}")

    @abstractmethod
    def trigger_job(self, payload: Dict[str, Any]) -> str:
        raise NotImplementedError

    @abstractmethod
    def get_job_status(self, cloud_job_id: str) -> Dict[str, Any]:
        raise NotImplementedError

    def _model(self, fallback: str) -> str:
        return self.extra_config.get("model_id") or fallback

    def _path(self, name: str, fallback: str) -> str:
        return self.extra_config.get(name) or fallback

    def _job_id(self, data: Dict[str, Any]) -> str:
        for key in ("id", "job_id", "task_id", "request_id"):
            value = data.get(key)
            if value:
                return str(value)
        for container in ("data", "output", "result"):
            nested = data.get(container)
            if isinstance(nested, dict):
                for key in ("id", "taskId", "job_id", "request_id"):
                    value = nested.get(key)
                    if value:
                        return str(value)
        raise ValueError("Provider response does not contain a job id")

    def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        headers = dict(kwargs.pop("headers", {}) or {})
        headers.setdefault("Authorization", f"Bearer {self.api_key}")
        max_attempts = 3
        last_exc: Exception | None = None
        for attempt in range(max_attempts):
            try:
                with httpx.Client(timeout=60.0, follow_redirects=True) as client:
                    response = client.request(method, url, headers=headers, **kwargs)
                    if response.status_code in RETRYABLE_HTTP_STATUS_CODES and attempt < max_attempts - 1:
                        time.sleep(2 ** attempt)
                        continue
                    response.raise_for_status()
                    return response
            except (httpx.TimeoutException, httpx.ConnectError) as exc:
                last_exc = exc
                if attempt < max_attempts - 1:
                    time.sleep(2 ** attempt)
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    def _json_request(self, method: str, url: str, **kwargs: Any) -> Dict[str, Any]:
        return self._request(method, url, **kwargs).json()

    def download_result(self, result_url: str, output_path: str) -> str:
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        headers = {"Authorization": f"Bearer {self.api_key}"}
        with httpx.Client(timeout=120.0, follow_redirects=True) as client:
            with client.stream("GET", result_url, headers=headers) as response:
                response.raise_for_status()
                with open(output_path, "wb") as handle:
                    for chunk in response.iter_bytes():
                        handle.write(chunk)
        return output_path
