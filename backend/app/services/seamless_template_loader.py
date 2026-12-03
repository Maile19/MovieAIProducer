import json
import os
from pathlib import Path

def load_seamless_template():
    template_path = Path("/home/ubuntu/MovieAIProducer/backend/app/templates/seamless_ai_video_prompt_template.json")
    if not template_path.exists():
        return {
            "template_name": "default-fallback",
            "rules": {},
            "prompt_structure": "{scene_description}"
        }
    with open(template_path, "r") as f:
        data = json.load(f)
        return data

def get_template_content():
    # Load the raw content of the prompt template file
    template_path = Path("/home/ubuntu/MovieAIProducer/backend/app/templates/seamless_ai_video_prompt_template.json")
    if not template_path.exists():
        return "No template found."
    with open(template_path, "r") as f:
        return f.read()
