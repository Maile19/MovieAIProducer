import { resolveMediaUrl } from "@/lib/api";

export interface PreviewDownloadTarget {
  url: string;
  filenameBase: string;
}

export interface ShotPreviewCandidate {
  id: string;
  shot_number: number;
  preview_url?: string | null;
  fg_bg_layers?: Record<string, unknown> | null;
}

export interface SceneAllDownloadResolution {
  targets: PreviewDownloadTarget[];
  totalShots: number;
  shotsWithImages: number;
  missingShotsCount: number;
}

export interface MultiDownloadResult {
  downloadedCount: number;
  failedCount: number;
  filenames: string[];
}

const MIME_TO_EXTENSION: Record<string, string> = {
  "image/jpeg": "jpg",
  "image/jpg": "jpg",
  "image/png": "png",
  "image/webp": "webp",
  "image/gif": "gif",
  "image/svg+xml": "svg",
};

const ALLOWED_URL_EXTENSIONS = new Set(["jpg", "jpeg", "png", "webp", "gif", "svg"]);

/**
 * Determine the image file extension from response MIME type or URL path, defaulting to "jpg".
 */
export function resolveImageExtension(mimeType?: string | null, url?: string | null): string {
  const normalizedMime = (mimeType || "").toLowerCase().split(";")[0].trim();
  if (normalizedMime && MIME_TO_EXTENSION[normalizedMime]) {
    return MIME_TO_EXTENSION[normalizedMime];
  }

  if (url && !url.startsWith("data:")) {
    const cleanPath = url.split("?")[0].split("#")[0];
    const match = cleanPath.match(/\.([a-zA-Z0-9]{2,5})$/);
    if (match) {
      const ext = match[1].toLowerCase();
      if (ALLOWED_URL_EXTENSIONS.has(ext)) {
        return ext === "jpeg" ? "jpg" : ext;
      }
    }
  }

  return "jpg";
}

/**
 * Extract normalized preview image URL from a shot record.
 */
export function getShotPreviewUrl(shot: ShotPreviewCandidate): string | null {
  const direct = shot.preview_url?.trim();
  if (direct) return direct;
  const layerUrl =
    typeof shot.fg_bg_layers?.preview_url === "string"
      ? shot.fg_bg_layers.preview_url.trim()
      : "";
  return layerUrl || null;
}

/**
 * Resolve all shot preview images for a scene (ordered by shot_number),
 * falling back to the scene keyframe preview URL when no shot-level images exist yet.
 */
export function resolveSceneAllDownloadTargets(params: {
  sceneNumber: number;
  scenePreviewUrl?: string | null;
  shots?: ShotPreviewCandidate[];
}): SceneAllDownloadResolution {
  const sceneNum = params.sceneNumber ?? 1;
  const sceneUrl = params.scenePreviewUrl?.trim() || "";
  const sortedShots = [...(params.shots || [])].sort(
    (a, b) => (a.shot_number ?? 0) - (b.shot_number ?? 0)
  );

  const targets: PreviewDownloadTarget[] = [];
  for (const shot of sortedShots) {
    const shotUrl = getShotPreviewUrl(shot);
    if (shotUrl) {
      targets.push({
        url: shotUrl,
        filenameBase: `scene_${sceneNum}_shot_${shot.shot_number}`,
      });
    }
  }

  const shotsWithImages = targets.length;
  const totalShots = sortedShots.length;
  const missingShotsCount = Math.max(0, totalShots - shotsWithImages);

  if (targets.length === 0 && sceneUrl) {
    targets.push({
      url: sceneUrl,
      filenameBase: `scene_${sceneNum}_preview`,
    });
  }

  return {
    targets,
    totalShots,
    shotsWithImages,
    missingShotsCount,
  };
}

/**
 * Resolve which preview image (scene keyframe or active shot) should be downloaded
 * along with its normalized filename base.
 */
export function resolveScenePreviewDownloadTarget(params: {
  sceneNumber: number;
  scenePreviewUrl?: string | null;
  shots?: ShotPreviewCandidate[];
  activeShotId?: string | null;
}): PreviewDownloadTarget | null {
  const sceneNum = params.sceneNumber ?? 1;
  const sceneUrl = params.scenePreviewUrl?.trim() || "";
  const shots = params.shots || [];
  const activeShot = params.activeShotId
    ? shots.find((shot) => shot.id === params.activeShotId) || null
    : null;
  const activeShotUrl = (activeShot && getShotPreviewUrl(activeShot)) || "";

  // Prefer shot-specific naming when an active shot has its own distinct preview image
  if (activeShot && activeShotUrl && (!sceneUrl || activeShotUrl !== sceneUrl)) {
    return {
      url: activeShotUrl,
      filenameBase: `scene_${sceneNum}_shot_${activeShot.shot_number}`,
    };
  }

  if (sceneUrl) {
    return {
      url: sceneUrl,
      filenameBase: `scene_${sceneNum}_preview`,
    };
  }

  const fallbackShot = shots.find((shot) => Boolean(getShotPreviewUrl(shot)));
  const fallbackShotUrl = fallbackShot ? getShotPreviewUrl(fallbackShot) : null;
  if (fallbackShot && fallbackShotUrl) {
    return {
      url: fallbackShotUrl,
      filenameBase: `scene_${sceneNum}_shot_${fallbackShot.shot_number}`,
    };
  }

  return null;
}

/**
 * Copy text to clipboard using the Clipboard API with a textarea fallback.
 */
export async function copyTextToClipboard(text: string): Promise<void> {
  if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return;
    } catch {
      // Fall through to execCommand fallback if Clipboard API permission fails
    }
  }

  if (typeof document === "undefined") {
    throw new Error("Clipboard API unavailable");
  }

  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.setAttribute("readonly", "");
  textarea.style.position = "fixed";
  textarea.style.opacity = "0";
  textarea.style.pointerEvents = "none";
  document.body.appendChild(textarea);
  textarea.select();
  const copied = document.execCommand("copy");
  document.body.removeChild(textarea);
  if (!copied) {
    throw new Error("Failed to copy text to clipboard");
  }
}

async function fetchImageAsBlobUrl(
  rawUrl: string,
  filenameBase: string
): Promise<{ blobUrl: string; filename: string } | null> {
  const resolvedUrl = resolveMediaUrl(rawUrl);
  if (!resolvedUrl) return null;

  const isDataOrBlob = resolvedUrl.startsWith("data:") || resolvedUrl.startsWith("blob:");
  const isSameOrigin =
    isDataOrBlob ||
    resolvedUrl.startsWith("/") ||
    (typeof window !== "undefined" &&
      new URL(resolvedUrl, window.location.origin).origin === window.location.origin);

  const response = await fetch(resolvedUrl, {
    method: "GET",
    ...(isSameOrigin && !isDataOrBlob ? { credentials: "include" as RequestCredentials } : {}),
  });

  if (!response.ok) {
    throw new Error(`Image fetch failed (${response.status})`);
  }

  const blob = await response.blob();
  if (!blob || blob.size === 0 || blob.type.toLowerCase().startsWith("text/html")) {
    throw new Error("Fetched response is not a valid image payload");
  }

  const ext = resolveImageExtension(blob.type, resolvedUrl);
  const filename = `${filenameBase}.${ext}`;
  const blobUrl = URL.createObjectURL(blob);
  return { blobUrl, filename };
}

function triggerBlobDownload(
  blobUrl: string,
  filename: string,
  revokeDelayMs: number = 10000
): void {
  const anchor = document.createElement("a");
  anchor.href = blobUrl;
  anchor.download = filename;
  anchor.style.display = "none";
  document.body.appendChild(anchor);
  anchor.click();
  document.body.removeChild(anchor);
  setTimeout(() => URL.revokeObjectURL(blobUrl), revokeDelayMs);
}

/**
 * Fallback download via a direct anchor when fetch->blob is blocked
 * (typically CORS on cross-origin image hosts). The `download` attribute
 * is ignored for cross-origin URLs by some browsers, which then open the
 * image instead of saving it — still better than silently losing the asset.
 */
function triggerDirectDownload(rawUrl: string, filename: string): boolean {
  const resolvedUrl = resolveMediaUrl(rawUrl);
  if (!resolvedUrl || typeof document === "undefined") return false;

  const anchor = document.createElement("a");
  anchor.href = resolvedUrl;
  anchor.download = filename;
  anchor.target = "_blank";
  anchor.rel = "noopener noreferrer";
  anchor.style.display = "none";
  document.body.appendChild(anchor);
  anchor.click();
  document.body.removeChild(anchor);
  return true;
}

/**
 * Fetch a full-resolution image as a Blob and trigger an immediate browser file download
 * without opening a new tab.
 */
export async function downloadImageFromUrl(
  rawUrl: string,
  filenameBase: string
): Promise<{ filename: string } | null> {
  const fetched = await fetchImageAsBlobUrl(rawUrl, filenameBase);
  if (!fetched) return null;

  triggerBlobDownload(fetched.blobUrl, fetched.filename);
  return { filename: fetched.filename };
}

/**
 * Prefetch multiple images in parallel and trigger staggered browser downloads
 * so Chrome Desktop and Chrome Android do not drop or block consecutive downloads.
 *
 * With `fallbackDirectLink`, targets whose blob fetch failed (e.g. CORS)
 * are retried once via a direct `<a download>` anchor, keeping the same
 * stagger so consecutive downloads are not dropped.
 */
export async function downloadMultipleImages(
  targets: PreviewDownloadTarget[],
  options?: { staggerMs?: number; fallbackDirectLink?: boolean }
): Promise<MultiDownloadResult> {
  if (!targets.length) {
    return { downloadedCount: 0, failedCount: 0, filenames: [] };
  }

  const staggerMs = options?.staggerMs ?? 450;
  const settled = await Promise.allSettled(
    targets.map((target) => fetchImageAsBlobUrl(target.url, target.filenameBase))
  );

  const readyItems: Array<{ blobUrl: string; filename: string }> = [];
  const failedTargets: PreviewDownloadTarget[] = [];

  settled.forEach((res, index) => {
    if (res.status === "fulfilled" && res.value) {
      readyItems.push(res.value);
    } else {
      failedTargets.push(targets[index]);
    }
  });

  let failedCount = failedTargets.length;
  const filenames: string[] = [];
  for (let i = 0; i < readyItems.length; i++) {
    if (i > 0 && staggerMs > 0) {
      await new Promise((resolve) => setTimeout(resolve, staggerMs));
    }
    const item = readyItems[i];
    try {
      triggerBlobDownload(item.blobUrl, item.filename);
      filenames.push(item.filename);
    } catch {
      failedCount++;
      URL.revokeObjectURL(item.blobUrl);
    }
  }

  if (options?.fallbackDirectLink && failedTargets.length > 0) {
    for (let i = 0; i < failedTargets.length; i++) {
      if (staggerMs > 0) {
        await new Promise((resolve) => setTimeout(resolve, staggerMs));
      }
      const target = failedTargets[i];
      const filename = `${target.filenameBase}.${resolveImageExtension(null, target.url)}`;
      try {
        if (triggerDirectDownload(target.url, filename)) {
          filenames.push(filename);
          failedCount--;
        }
      } catch {
        // Keep the original failedCount for this target.
      }
    }
  }

  return {
    downloadedCount: filenames.length,
    failedCount,
    filenames,
  };
}
