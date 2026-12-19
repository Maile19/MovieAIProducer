// Unit tests for canonical storyline normalization + Import Preview.
// Run: node --test src/lib/storylineImport.test.mjs   (from frontend/)
import { describe, it } from "node:test";
import assert from "node:assert/strict";
import {
  PRESERVED_SCENE_EXTRA_KEYS,
  canonicalCharacterSpelling,
  canonicalLockSpelling,
  dialogueModeForName,
  normalizeStorylinePayload,
  parseStorylineJson,
  previewStoryline,
  storylinePreviewBanner,
  strictNonVerbalLockForRoster,
} from "./storylineImport.ts";

const ROSTER = ["Aria", "Mother", "Ignis"];

function canonicalScene(n, total = 12) {
  return {
    scene_number: n,
    act: n <= 3 ? 1 : n <= 6 ? 2 : n <= 9 ? 3 : 4,
    title: `Title ${n}`,
    location: `INT. Location ${n} - DAY`,
    time_of_day: "DAY",
    characters_present: ["Aria", "Mother"],
    beat_goal: `Hero pursues objective ${n}`,
    conflict: `Conflict ${n}`,
    plot_summary: `Summary ${n}`,
    transition_out: "Hard cut",
  };
}

function canonicalStoryline(total = 12) {
  return {
    template_version: "1.0",
    kind: "movieai_blue_screen_storyline",
    total_scenes: total,
    project: {
      id: "p-1",
      title: "Film",
      total_scenes: total,
      structure_type: "4_act",
      character_roster: ROSTER,
    },
    scenes: Array.from({ length: total }, (_, i) => canonicalScene(i + 1, total)),
  };
}

function legacyExportScene(n) {
  return {
    id: `scene-${n}`,
    act_number: canonicalScene(n).act,
    scene_number: n,
    slugline: `INT. Location ${n} - DAY`,
    narrative_goal: `Hero pursues objective ${n}`,
    duration_target: 9,
    status: "PLANNED",
    speaking_character: "Aria",
    dialogue: `Line ${n}`,
    transition_type: "NONE",
    shots: [],
  };
}

describe("normalizeStorylinePayload envelopes", () => {
  it("passes canonical root scenes through", () => {
    const result = normalizeStorylinePayload(canonicalStoryline());
    assert.equal(result.unwrappedFrom, "scenes");
    assert.equal(result.sceneCount, 12);
  });

  it("unwraps Export JSON {ok, data:{scenes}} legacy package", () => {
    const payload = {
      ok: true,
      data: {
        project: { id: "p-1", total_scenes: 12 },
        scenes: Array.from({ length: 12 }, (_, i) => legacyExportScene(i + 1)),
      },
    };
    const result = normalizeStorylinePayload(payload);
    assert.equal(result.unwrappedFrom, "data.scenes");
    assert.equal(result.sceneCount, 12);
    assert.equal(result.storyline.scenes[0].beat_goal, "Hero pursues objective 1");
    assert.equal(result.storyline.scenes[0].plot_summary, "Line 1");
    assert.ok(result.warnings.some((w) => w.includes("Unwrapped storyline")));
    assert.ok(result.warnings.some((w) => w.includes("alias")));
  });

  it("prefers data.storyline.scenes over legacy data.scenes", () => {
    const payload = {
      data: {
        storyline: canonicalStoryline(),
        scenes: [legacyExportScene(1)],
      },
    };
    const result = normalizeStorylinePayload(payload);
    assert.equal(result.unwrappedFrom, "data.storyline.scenes");
    assert.equal(result.sceneCount, 12);
  });

  it("flattens acts[].scenes into root scenes", () => {
    const canonical = canonicalStoryline();
    const payload = {
      project: canonical.project,
      acts: [
        { act_number: 1, scenes: canonical.scenes.slice(0, 6) },
        { act_number: 2, scenes: canonical.scenes.slice(6) },
      ],
    };
    const result = normalizeStorylinePayload(payload);
    assert.equal(result.unwrappedFrom, "acts[].scenes");
    assert.equal(result.sceneCount, 12);
  });

  it("reports inspected paths for empty payloads", () => {
    const result = normalizeStorylinePayload({ scenes: [] });
    assert.equal(result.sceneCount, 0);
    assert.ok(result.inspectedPaths.includes("data.scenes"));
    assert.ok(result.inspectedPaths.includes("acts[].scenes"));
  });
});

describe("previewStoryline", () => {
  it("previews the canonical template shape cleanly", () => {
    const preview = previewStoryline(canonicalStoryline(), ROSTER);
    assert.equal(preview.sceneCount, 12);
    assert.deepEqual(preview.errors, []);
    assert.deepEqual(preview.unknownCharacters, []);
    assert.deepEqual(preview.matchedCharacters, ["Aria", "Mother"]);
  });

  it("previews a downloaded Export JSON package (the reported bug)", () => {
    const payload = {
      data: {
        scenes: Array.from({ length: 12 }, (_, i) => legacyExportScene(i + 1)),
      },
    };
    const preview = previewStoryline(payload, ROSTER);
    assert.equal(preview.sceneCount, 12);
    assert.equal(preview.unwrappedFrom, "data.scenes");
    assert.deepEqual(preview.errors, []);
  });

  it("empty payload names inspected candidate paths", () => {
    const preview = previewStoryline({}, ROSTER);
    assert.equal(preview.sceneCount, 0);
    assert.ok(preview.errors[0].includes("No scenes found"));
    assert.ok(preview.errors[0].includes("inspected_paths"));
    assert.ok(preview.inspectedPaths.includes("storyline.scenes"));
  });

  it("non-contiguous scene numbers are hard errors with exact numbers", () => {
    const storyline = canonicalStoryline();
    storyline.scenes = storyline.scenes.filter((s) => s.scene_number !== 5);
    storyline.total_scenes = 11;
    storyline.project.total_scenes = 11;
    const preview = previewStoryline(storyline, ROSTER);
    assert.deepEqual(preview.missingSceneNumbers, [5]);
    assert.ok(preview.errors.some((e) => e.includes("missing scene_number(s) 5")));
  });

  it("unknown characters are warnings, not errors, with scene lists", () => {
    const storyline = canonicalStoryline();
    storyline.scenes[0] = {
      ...storyline.scenes[0],
      characters_present: ["Aria", "Ghost NPC"],
    };
    storyline.scenes[2] = {
      ...storyline.scenes[2],
      characters_present: ["Ghost NPC"],
    };
    const preview = previewStoryline(storyline, ROSTER);
    assert.deepEqual(preview.errors, []);
    assert.deepEqual(preview.unknownCharacters, ["Ghost NPC"]);
    assert.deepEqual(preview.unknownCharacterScenes, { "Ghost NPC": [1, 3] });
    assert.ok(preview.warnings.some((w) => w.includes("Ghost NPC")));
  });

  it("empty required scene text fails with the scene and field named", () => {
    const storyline = canonicalStoryline();
    storyline.scenes[2] = { ...storyline.scenes[2], plot_summary: "  " };
    const preview = previewStoryline(storyline, ROSTER);
    assert.ok(
      preview.errors.some(
        (e) => e.includes("scene 3") && e.includes("'plot_summary'")
      )
    );
  });
});

describe("regression lock: precedence, declared total, immutability", () => {
  it("data.storyline.scenes beats data.scenes, storyline.scenes, project.scenes", () => {
    const payload = {
      storyline: { scenes: [legacyExportScene(1), legacyExportScene(2)] },
      data: {
        storyline: canonicalStoryline(),
        scenes: [legacyExportScene(1)],
      },
      project: { scenes: [legacyExportScene(1)] },
    };
    const result = normalizeStorylinePayload(payload);
    assert.equal(result.unwrappedFrom, "data.storyline.scenes");
    assert.equal(result.sceneCount, 12);
  });

  it("data.scenes beats storyline.scenes and project.scenes", () => {
    const payload = {
      storyline: { scenes: [legacyExportScene(1), legacyExportScene(2)] },
      data: { scenes: [legacyExportScene(1), legacyExportScene(2), legacyExportScene(3)] },
      project: { scenes: [legacyExportScene(1)] },
    };
    const result = normalizeStorylinePayload(payload);
    assert.equal(result.unwrappedFrom, "data.scenes");
    assert.equal(result.sceneCount, 3);
  });

  it("declared total_scenes mismatch is a hard preview error (backend parity)", () => {
    const storyline = canonicalStoryline();
    storyline.total_scenes = 50;
    const preview = previewStoryline(storyline, ROSTER);
    assert.ok(
      preview.errors.some((e) =>
        e.includes("declared total_scenes (50) does not equal scenes length (12)")
      )
    );
  });

  it("preview and normalize do not mutate the input payload", () => {
    const payload = {
      data: { scenes: Array.from({ length: 12 }, (_, i) => legacyExportScene(i + 1)) },
    };
    const before = JSON.stringify(payload);
    previewStoryline(payload, ROSTER);
    normalizeStorylinePayload(payload);
    assert.equal(JSON.stringify(payload), before);
  });

  it("roster mismatch fixture: named unknowns warn with exact scenes", () => {
    const storyline = canonicalStoryline();
    const byScene = { 3: "Dr Aris Thorne", 7: "Inquisitor Vaelin", 9: "Lord Aldrich", 11: "Mother" };
    storyline.scenes = storyline.scenes.map((scene) => ({
      ...scene,
      characters_present: ["Aria", ...(byScene[scene.scene_number] ? [byScene[scene.scene_number]] : [])],
    }));
    const preview = previewStoryline(storyline, ["Aria"]);
    assert.deepEqual(preview.errors, []);
    assert.deepEqual(preview.unknownCharacterScenes, {
      "Dr Aris Thorne": [3],
      "Inquisitor Vaelin": [7],
      "Lord Aldrich": [9],
      Mother: [11],
    });
    assert.ok(preview.warnings.some((w) => w.includes("Inquisitor Vaelin (scenes [7])")));
  });

  it("closing FADE OUT. survives normalization verbatim", () => {
    const storyline = canonicalStoryline();
    storyline.scenes[storyline.scenes.length - 1].transition_out = "FADE OUT.";
    const result = normalizeStorylinePayload(storyline);
    assert.equal(result.storyline.scenes[11].transition_out, "FADE OUT.");
  });
});

describe("diagnostics fields (0-scene root-cause visibility)", () => {
  it("empty payload reports detectedKeys/envelopePath/rawSceneType", () => {
    const preview = previewStoryline({ data: { scenes: [] } }, ROSTER);
    assert.equal(preview.sceneCount, 0);
    assert.deepEqual(preview.detectedKeys, ["data"]);
    assert.equal(preview.envelopePath, null);
    assert.equal(preview.rawSceneType, "missing");
    assert.ok(preview.inspectedPaths.includes("data.scenes"));
  });

  it("export-package payload reports envelopePath=data.scenes", () => {
    const payload = {
      data: { scenes: Array.from({ length: 12 }, (_, i) => legacyExportScene(i + 1)) },
    };
    const preview = previewStoryline(payload, ROSTER);
    assert.equal(preview.envelopePath, "data.scenes");
    assert.deepEqual(preview.detectedKeys, ["data"]);
    assert.equal(preview.rawSceneType, "missing");
    const normalized = normalizeStorylinePayload(payload);
    assert.equal(normalized.envelopePath, "data.scenes");
  });

  it("root scenes payload reports rawSceneType array(N)", () => {
    const preview = previewStoryline(canonicalStoryline(), ROSTER);
    assert.equal(preview.envelopePath, "scenes");
    assert.equal(preview.rawSceneType, "array(12)");
  });
});

describe("parseStorylineJson + dialogue modes", () => {
  it("reports malformed JSON without throwing", () => {
    const result = parseStorylineJson("{not json");
    assert.equal(result.ok, false);
    assert.ok(result.error.includes("Malformed JSON"));
  });

  it("parses valid JSON", () => {
    const result = parseStorylineJson('{"scenes":[]}');
    assert.equal(result.ok, true);
  });

  it("locks Mother/Ignis/Umbra/Cinder to NON_VERBAL_ONLY", () => {
    assert.equal(dialogueModeForName("Mother"), "NON_VERBAL_ONLY");
    assert.equal(dialogueModeForName("ignis"), "NON_VERBAL_ONLY");
    assert.equal(dialogueModeForName("Aria"), "VERBAL_ALLOWED");
    assert.equal(dialogueModeForName("Aria", "NON_VERBAL_ONLY"), "NON_VERBAL_ONLY");
    assert.deepEqual(strictNonVerbalLockForRoster(ROSTER), {
      enabled: true,
      characters: ["Mother", "Ignis"],
      dialogue_mode: "NON_VERBAL_ONLY",
    });
  });
});

describe("final-sync: canonical root export + character casing", () => {
  it("fresh export shape (root scenes + data.storyline) needs no unwrap", () => {
    const canonical = canonicalStoryline();
    const payload = {
      ...canonical,
      data: { storyline: canonical, scenes: [legacyExportScene(1)] },
    };
    const result = normalizeStorylinePayload(payload);
    assert.equal(result.unwrappedFrom, "scenes");
    assert.equal(result.sceneCount, 12);
    assert.ok(!result.warnings.some((w) => w.includes("Unwrapped storyline")));
    const preview = previewStoryline(payload, ROSTER);
    assert.equal(preview.unwrappedFrom, "scenes");
    assert.deepEqual(preview.errors, []);
  });

  it("resolves canonical spellings (lock wins, roster next, verbatim last)", () => {
    assert.equal(canonicalLockSpelling("ignis"), "Ignis");
    assert.equal(canonicalLockSpelling("Aria"), null);
    assert.equal(canonicalCharacterSpelling("ignis", ["Ignis"]), "Ignis");
    assert.equal(canonicalCharacterSpelling("ignis", []), "Ignis");
    assert.equal(canonicalCharacterSpelling("aria", ["Aria"]), "Aria");
    assert.equal(canonicalCharacterSpelling("Ghost NPC", ["Aria"]), "Ghost NPC");
    assert.deepEqual(strictNonVerbalLockForRoster(["ignis", "Mother"]).characters, [
      "Ignis",
      "Mother",
    ]);
  });

  it("preview matches lowercase ignis to Ignis with verbatim traceability", () => {
    const storyline = canonicalStoryline();
    storyline.scenes[0] = { ...storyline.scenes[0], characters_present: ["ignis"] };
    storyline.scenes[1] = {
      ...storyline.scenes[1],
      characters_present: ["IGNIS", "aria"],
    };
    const preview = previewStoryline(storyline, ROSTER);
    assert.deepEqual(preview.errors, []);
    assert.deepEqual(preview.unknownCharacters, []);
    assert.ok(preview.matchedCharacters.includes("Ignis"));
    assert.ok(!preview.matchedCharacters.includes("ignis"));
    assert.ok(
      preview.warnings.some(
        (w) => w.includes("'ignis'") && w.includes("canonical lock spelling 'Ignis'")
      )
    );
    assert.ok(
      preview.warnings.some(
        (w) => w.includes("'aria'") && w.includes("roster spelling 'Aria'")
      )
    );
  });

  it("unknown locked variant previews under canonical spelling", () => {
    const storyline = canonicalStoryline();
    storyline.scenes[0] = { ...storyline.scenes[0], characters_present: ["ignis"] };
    const preview = previewStoryline(storyline, ["Aria", "Mother"]);
    assert.deepEqual(preview.unknownCharacters, ["Ignis"]);
    assert.deepEqual(preview.unknownCharacterScenes, { Ignis: [1] });
    assert.ok(preview.warnings.some((w) => w.includes("'ignis'")));
  });
});

describe("final-sync: preview banner states are unambiguous", () => {
  it("clean preview is an explicit pass", () => {
    const banner = storylinePreviewBanner(previewStoryline(canonicalStoryline(), ROSTER));
    assert.equal(banner.tone, "pass");
    assert.ok(banner.text.includes("contiguous 1..12"));
    assert.ok(banner.text.includes("Ready to import"));
  });

  it("warnings-only preview passes numbering but flags warnings", () => {
    const storyline = canonicalStoryline();
    storyline.scenes[0] = {
      ...storyline.scenes[0],
      characters_present: ["Aria", "Ghost NPC"],
    };
    const banner = storylinePreviewBanner(previewStoryline(storyline, ROSTER));
    assert.equal(banner.tone, "warning");
    assert.ok(banner.text.includes("contiguous 1..12"));
    assert.ok(banner.text.includes("do not block import"));
  });

  it("scene-number gaps are errors naming the exact numbers", () => {
    const storyline = canonicalStoryline();
    storyline.scenes = storyline.scenes.filter((s) => s.scene_number !== 5);
    storyline.total_scenes = 11;
    storyline.project.total_scenes = 11;
    const banner = storylinePreviewBanner(previewStoryline(storyline, ROSTER));
    assert.equal(banner.tone, "error");
    assert.ok(banner.text.includes("must be contiguous 1..11"));
    assert.ok(banner.text.includes("missing 5"));
  });

  it("non-number errors are blocking validation failures", () => {
    const storyline = canonicalStoryline();
    storyline.scenes[2] = { ...storyline.scenes[2], plot_summary: "  " };
    const banner = storylinePreviewBanner(previewStoryline(storyline, ROSTER));
    assert.equal(banner.tone, "error");
    assert.ok(banner.text.includes("Validation failed"));
  });

  it("empty preview is idle, not pass or error", () => {
    const banner = storylinePreviewBanner(previewStoryline({}, ROSTER));
    assert.equal(banner.tone, "idle");
    assert.equal(banner.text, "No scenes detected.");
  });
});

describe("full-export: director extras preserved verbatim", () => {
  it("allowlist carries director metadata, excludes generic custom_key", () => {
    for (const key of ["director_note", "camera_blocking", "mood", "tags"]) {
      assert.ok(PRESERVED_SCENE_EXTRA_KEYS.includes(key), key);
    }
    assert.ok(!PRESERVED_SCENE_EXTRA_KEYS.includes("custom_key"));
  });

  it("normalize + preview keep director_note/camera_blocking/mood/tags", () => {
    const storyline = canonicalStoryline();
    storyline.scenes[0] = {
      ...storyline.scenes[0],
      director_note: "hold two beats",
      camera_blocking: "Aria left, Ignis right",
      mood: "tense",
      tags: ["cold-open", "plant"],
    };
    const result = normalizeStorylinePayload(storyline);
    const scene = result.storyline.scenes[0];
    assert.equal(scene.director_note, "hold two beats");
    assert.equal(scene.camera_blocking, "Aria left, Ignis right");
    assert.equal(scene.mood, "tense");
    assert.deepEqual(scene.tags, ["cold-open", "plant"]);
    const preview = previewStoryline(storyline, ROSTER);
    assert.deepEqual(preview.errors, []);
  });

  it("root export_status/bible/export_manifest keys do not disturb preview", () => {
    const canonical = canonicalStoryline();
    const payload = {
      ...canonical,
      export_status: { status: "DRAFT_UNVERIFIED" },
      bible: { version: 3 },
      export_manifest: { manifest_version: "1.0", total_scenes: 12 },
      data: { storyline: canonical },
    };
    const preview = previewStoryline(payload, ROSTER);
    assert.equal(preview.unwrappedFrom, "scenes");
    assert.deepEqual(preview.errors, []);
  });
});
