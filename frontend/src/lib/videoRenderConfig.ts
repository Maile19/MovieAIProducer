export interface SceneRenderConfig {
  engine: string;
  providerKey: string;
  resolution: "720p" | "1080p";
  aspectRatio: "16:9" | "9:16" | "2.39:1";
  fps: 24 | 30;
  useElevenlabsAudio: boolean;
}

export const DEFAULT_RENDER_CONFIG: SceneRenderConfig = {
  engine: "magi_2",
  providerKey: "auto_best",
  resolution: "1080p",
  aspectRatio: "16:9",
  fps: 30,
  useElevenlabsAudio: true,
};

const storageKey = (projectId: string) => `movieai:render-config:${projectId}`;

export function loadSceneRenderConfig(projectId: string): SceneRenderConfig {
  if (typeof window === "undefined") return DEFAULT_RENDER_CONFIG;
  try {
    const raw = window.localStorage.getItem(storageKey(projectId));
    if (!raw) return DEFAULT_RENDER_CONFIG;
    const parsed = JSON.parse(raw) as Partial<SceneRenderConfig>;
    return { ...DEFAULT_RENDER_CONFIG, ...parsed };
  } catch {
    return DEFAULT_RENDER_CONFIG;
  }
}

export function saveSceneRenderConfig(projectId: string, config: SceneRenderConfig): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(storageKey(projectId), JSON.stringify(config));
  } catch {
    return;
  }
}
