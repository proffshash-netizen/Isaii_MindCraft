const API_BASE = (process.env.NEXT_PUBLIC_API_URL || "").replace(/\/$/, "");

export type TaskStatus = "queued" | "processing" | "done" | "failed";

export interface UploadResponse {
  success: boolean;
  task_id: string;
  cached?: boolean;
  image_filename?: string;
  message?: string;
}

export interface TaskStatusResponse {
  task_id: string;
  status: TaskStatus;
  stage?: string;
  progress: string;
  glb_url?: string;
  error?: string;
}

export function resolveAssetUrl(path: string): string {
  if (!path) return path;
  if (path.startsWith("http://") || path.startsWith("https://") || path.startsWith("blob:")) {
    return path;
  }
  return API_BASE ? `${API_BASE}${path}` : path;
}

export async function uploadProductImage(file: File): Promise<UploadResponse> {
  const formData = new FormData();
  formData.append("file", file);

  // Always route uploads through the Next.js server route so UPLOAD_ACCESS_CODE
  // stays server-side and is never exposed in browser bundles.
  const res = await fetch("/api/upload", {
    method: "POST",
    body: formData,
  });

  if (!res.ok) {
    const detail = await res.json().catch(() => ({}));
    throw new Error(detail.detail || `Upload failed (${res.status})`);
  }

  return (await res.json()) as UploadResponse;
}

export async function pollTaskStatus(taskId: string): Promise<TaskStatusResponse> {
  const res = await fetch(`${API_BASE}/api/task/${encodeURIComponent(taskId)}`);
  if (!res.ok) {
    const detail = await res.json().catch(() => ({}));
    throw new Error(detail.detail || `Poll failed (${res.status})`);
  }
  return (await res.json()) as TaskStatusResponse;
}
