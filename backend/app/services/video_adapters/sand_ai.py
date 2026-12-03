from typing import Any, Dict

from backend.app.services.video_adapters.base_adapter import (
    BaseVideoAdapter,
    normalize_job_status,
)


class SandAIAdapter(BaseVideoAdapter):
    default_base_url = "https://api.sand.ai/v1"

    def trigger_job(self, payload: Dict[str, Any]) -> str:
        data = self._json_request(
            "POST",
            f"{self.base_url}{self._path('submit_path', '/video/generations')}",
            json={
                "model": self._model("magi-2-base"),
                "prompt": payload.get("prompt"),
                "start_frame": payload.get("start_frame"),
                "mid_frame": payload.get("mid_frame"),
                "end_frame": payload.get("end_frame"),
                "audio_input_url": payload.get("audio_input_url"),
                "duration": payload.get("duration", 10),
                "resolution": payload.get("resolution", "1080p"),
                "fps": payload.get("fps", 30),
            },
        )
        return self._job_id(data)

    def get_job_status(self, cloud_job_id: str) -> Dict[str, Any]:
        path = self._path("status_path", f"/video/generations/{cloud_job_id}")
        data = self._json_request("GET", f"{self.base_url}{path}")
        return normalize_job_status(data)
