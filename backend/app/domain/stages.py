"""Canonical Hollywood stage names (1-16).

Shared by the API and the studio dashboard read model so the UI label never
drifts from the pipeline definition.
"""

STAGE_NAMES: dict[int, str] = {
    1: "Concept & Logline Specification",
    2: "Genre & Visual Style Catalog (#Style)",
    3: "4-Act Storyboard & 50-Scene Blueprint",
    4: "Character Profile & Voice DNA",
    5: "Dynamic Character Evolution Matrix (#State)",
    6: "Environment Bible & Hero Prop Continuity",
    7: "Dialogue Pacing & Audio Bridge Calibration",
    8: "Cinematography Optics & Framing Matrix (#Cam, #Lens, #Comp)",
    9: "Cinematic Lighting & Performance Matrix (#Light, #Act)",
    10: "Prompt Transpilation & Compiler Freeze",
    11: "Generative Video & Audio Inference Execution",
    12: "Automated Biometric & Aesthetic QC Audit",
    13: "Timeline Multi-Track Assembly (NLE)",
    14: "Cinematic Color Timing & Film Emulation",
    15: "Soundtrack & Foley Acoustic Mastering",
    16: "Final Showrunner Master Cut Delivery",
}
