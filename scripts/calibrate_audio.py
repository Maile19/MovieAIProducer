import sqlite3
from typing import List, Dict, Any
from backend.app.services.audio_timeline import AudioTimelinePlanner

def main():
    conn = sqlite3.connect('/home/ubuntu/MovieAIProducer/data/movieai.db')
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    # Get scenes for project 'wandering-the-last-awakening' (id: 2e457809-9c31-4d6d-80f1-2a328e936064)
    scenes = cursor.execute("SELECT * FROM scenes WHERE project_id = '2e457809-9c31-4d6d-80f1-2a328e936064' ORDER BY scene_number").fetchall()

    planner = AudioTimelinePlanner()

    for scene in scenes:
        shots = cursor.execute("SELECT * FROM shots WHERE scene_id = ? ORDER BY shot_number", (scene['id'],)).fetchall()
        
        dialogue = " ".join([s['dialogue'] for s in shots if s['dialogue']])
        
        total_duration = sum([s['duration_seconds'] for s in shots])
        total_segments = len(shots) # Assuming each shot is a segment for simplicity or based on duration
        
        if total_segments == 0:
            print(f"Scene {scene['scene_number']}: No shots/dialogue")
            continue
            
        plan = planner.plan_timeline(dialogue, total_segments)
        
        print(f"Scene {scene['scene_number']} ({scene['slugline']}):")
        print(f"  Duration: {total_duration}s, Segments: {total_segments}")
        print(f"  Plan: {plan}")
        if plan['calibration_warning']:
            print(f"  WARNING: {plan['calibration_warning']}")

if __name__ == '__main__':
    main()
