from typing import Any, Dict

from backend.app.services.video_adapters.base_adapter import (
    BaseVideoAdapter,
    normalize_job_status,
)


class BytePlusModelArkAdapter(BaseVideoAdapter):
    default_base_url = "https://ark.ap-southeast.bytepluses.com/api/v3"

    def trigger_job(self, payload: Dict[str, Any]) -> str:
        content = [{"type": "text", "text": payload.get("prompt") or ""}]
        for field in ("start_frame", "mid_frame", "end_frame"):
            image_url = payload.get(field)
            if image_url:
                content.append({"type": "image_url", "image_url": {"url": image_url}})
        data = self._json_request(
            "POST",
            f"{self.base_url}{self._path('submit_path', '/contents/generations/tasks')}",
            json={"model": self._model("seedance-2-5-pro"), "content": content},
        )
        return self._job_id(data)

    def get_job_status(self, cloud_job_id: str) -> Dict[str, Any]:
        path = self._path("status_path", f"/contents/generations/tasks/{cloud_job_id}")
        data = self._json_request("GET", f"{self.base_url}{path}")
        return normalize_job_status(data)
