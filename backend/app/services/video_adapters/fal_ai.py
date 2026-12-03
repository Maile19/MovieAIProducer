from typing import Any, Dict

from backend.app.services.video_adapters.base_adapter import (
    BaseVideoAdapter,
    normalize_job_status,
)


class FalAIAdapter(BaseVideoAdapter):
    default_base_url = "https://queue.fal.run"

    def trigger_job(self, payload: Dict[str, Any]) -> str:
        model = self._model("fal-ai/kling-video/v2/master/text-to-video")
        submit_path = self._path("submit_path", f"/{model}")
        data = self._json_request(
            "POST",
            f"{self.base_url}{submit_path}",
            json={
                "prompt": payload.get("prompt"),
                "image_url": payload.get("start_frame"),
                "duration": payload.get("duration", 10),
                "resolution": payload.get("resolution", "1080p"),
            },
        )
        return self._job_id(data)

    def get_job_status(self, cloud_job_id: str) -> Dict[str, Any]:
        model = self._model("fal-ai/kling-video/v2/master/text-to-video")
        path = self._path("status_path", f"/{model}/requests/{cloud_job_id}")
        data = self._json_request("GET", f"{self.base_url}{path}")
        return normalize_job_status(data)
