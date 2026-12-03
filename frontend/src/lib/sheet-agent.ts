/**
 * sheet-agent.ts — backend API client for SheetAgent.
 *
 * All calls are authenticated with the saved Bearer token.
 *
 *   POST   /api/chat/                    { message, session_id, uploaded_file_path, attached_file_name }
 *                                         → { text, intent, action, session_id }
 *   GET    /api/chat/history             user's chat sessions
 *   GET    /api/chat/history/:id         messages of one session
 *   GET    /api/chat/session/:id         remembered sheet preview / file / last Excel
 *   DELETE /api/chat/history/:id
 *   POST   /api/upload/                  multipart file → { file_path, file_name, ... }
 *   GET    /api/download/excel/:filename streams the user's .xlsx
 *   WS     /ws/:session_id               live progress logs + excel_ready events
 */
import { fetchWithRetry } from "@/lib/utils";
import { authHeaders } from "./auth";
import { API_BASE, buildApiUrl, buildWebSocketUrl } from "./runtime-config";

export { API_BASE };

// ── Types ─────────────────────────────────────────────────────────────────────

export type ChatRole = "user" | "assistant";

export interface ClarifyOption {
  id: string;
  label: string;
  icon?: string;
  recommended?: boolean;
  header?: string; // theme picker: header colour swatch
  row_alt?: string; // theme picker: alternating row colour
  desc?: string; // chart picker: short description
}

export interface SheetData {
  columns: string[];
  rows: (string | number | null)[][];
  title?: string;
  totalRows?: number;
}

export interface ChartData {
  id: string;
  type: "bar" | "line" | "pie" | "area";
  title: string;
  data: Record<string, string | number>[];
  xKey: string;
  yKeys: string[];
}

export interface AgentFile {
  id: string;
  name: string;
  kind: "sheet" | "chart" | "doc";
  createdAt: string;
}

export interface ChatSession {
  id: string;
  title: string;
  message_count: string;
  created_at: string;
  updated_at: string;
}

interface SheetPreview {
  title: string;
  columns: string[];
  rows: (string | number | null)[][];
  total_rows: number;
}

export interface ChatAction {
  trigger?:
    | "download"
    | "clarify"
    | "quota_exceeded"
    | "approve_all"
    | "run_pipeline"
    | "hitl_theme"
    | "hitl_graph";
  filename?: string;
  title?: string;
  download_url?: string;
  waiting_for?: string;
  options?: ClarifyOption[];
  attached_file_name?: string;
  preview?: SheetPreview;
  chart?: ChartData;
}

export interface ChatMessage {
  id: string;
  role: ChatRole;
  text: string;
  trigger?: "clarify" | "download" | "quota_exceeded" | "hitl_theme" | "hitl_graph";
  options?: ClarifyOption[];
  sheet?: SheetData;
  charts?: ChartData[];
  files?: AgentFile[];
  filename?: string;
  fileTitle?: string;
  /** File name shown as a chip in the user's message bubble */
  attachedFileName?: string;
}

export interface BackendChatResponse {
  text: string;
  intent: string;
  action: ChatAction;
  session_id?: string;
}

export interface UploadResponse {
  session_id: string;
  file_name: string;
  file_type: string;
  file_path: string;
  message: string;
}

export interface SessionState {
  session_id: string;
  file?: { name: string; rows: number } | null;
  last_excel?: { filename: string; title: string } | null;
  preview?: SheetPreview;
  chart?: ChartData;
}

/** Error with the HTTP status, so callers can react to 401 (expired login). */
export class ApiError extends Error {
  constructor(
    message: string,
    public status: number,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

async function ensureOk(res: Response, fallback: string): Promise<Response> {
  if (res.ok) return res;
  const body = await res.json().catch(() => ({}));
  const detail = body.detail || body.message;
  const message =
    res.status === 401
      ? "Your session has expired. Please sign in again."
      : res.status === 413
        ? detail || "That file is too large."
        : res.status === 429
          ? "Too many requests — please wait a moment."
          : detail || `${fallback} (${res.status})`;
  throw new ApiError(message, res.status);
}

// ── Abort controller for the Stop button ─────────────────────────────────────

let _currentAbort: AbortController | null = null;

export function abortCurrentRequest() {
  _currentAbort?.abort();
  _currentAbort = null;
}

// ── Chat ──────────────────────────────────────────────────────────────────────

export async function sendMessage(
  message: string,
  sessionId?: string | null,
  uploadedFilePath?: string | null,
  attachedFileName?: string | null,
): Promise<BackendChatResponse> {
  _currentAbort = new AbortController();
  try {
    const res = await fetchWithRetry(buildApiUrl("/api/chat/"), {
      method: "POST",
      headers: { "Content-Type": "application/json", ...authHeaders() },
      signal: _currentAbort.signal,
      body: JSON.stringify({
        message,
        session_id: sessionId ?? null,
        uploaded_file_path: uploadedFilePath ?? null,
        attached_file_name: attachedFileName ?? null,
      }),
    });
    await ensureOk(res, "Server error");
    return res.json();
  } finally {
    _currentAbort = null;
  }
}

// ── Chat history ─────────────────────────────────────────────────────────────

export async function fetchChatHistory(): Promise<ChatSession[]> {
  const res = await fetchWithRetry(buildApiUrl("/api/chat/history"), { headers: authHeaders() });
  if (res.status === 401) return [];
  await ensureOk(res, "Failed to fetch history");
  return res.json();
}

export interface StoredMessage {
  id: string;
  role: "user" | "assistant";
  text: string;
  action: ChatAction;
  created_at: string;
}

export async function fetchChatMessages(sessionId: string): Promise<StoredMessage[]> {
  const res = await fetchWithRetry(
    buildApiUrl(`/api/chat/history/${encodeURIComponent(sessionId)}`),
    {
      headers: authHeaders(),
    },
  );
  await ensureOk(res, "Failed to fetch messages");
  return res.json();
}

export async function fetchSessionState(sessionId: string): Promise<SessionState> {
  const res = await fetchWithRetry(
    buildApiUrl(`/api/chat/session/${encodeURIComponent(sessionId)}`),
    {
      headers: authHeaders(),
    },
  );
  await ensureOk(res, "Failed to load session");
  return res.json();
}

export async function deleteChatSession(sessionId: string): Promise<void> {
  const res = await fetchWithRetry(
    buildApiUrl(`/api/chat/history/${encodeURIComponent(sessionId)}`),
    {
      method: "DELETE",
      headers: authHeaders(),
    },
  );
  await ensureOk(res, "Delete failed");
}

// ── File upload / download ───────────────────────────────────────────────────

export async function uploadFile(file: File): Promise<UploadResponse> {
  const form = new FormData();
  form.append("file", file);
  const res = await fetchWithRetry(buildApiUrl("/api/upload/"), {
    method: "POST",
    headers: authHeaders(),
    body: form,
  });
  await ensureOk(res, "Upload failed");
  return res.json();
}

export async function downloadExcel(filename: string): Promise<Blob> {
  const res = await fetchWithRetry(
    buildApiUrl(`/api/download/excel/${encodeURIComponent(filename)}`),
    {
      headers: authHeaders(),
    },
  );
  if (res.status === 404) {
    throw new ApiError("File has expired or was removed. Ask me to rebuild it.", 404);
  }
  await ensureOk(res, "Download failed");
  return res.blob();
}

// ── WebSocket live logs ──────────────────────────────────────────────────────

export type LogLevel = "info" | "warning" | "error" | "success";

export interface LogEntry {
  timestamp: string;
  agent: string;
  message: string;
  level: LogLevel;
}

type WsCallback = (event: { type: string; data: unknown }) => void;
let _wsSocket: WebSocket | null = null;
let _wsCallback: WsCallback | null = null;

export function connectWebSocket(sessionId: string, onEvent: WsCallback) {
  if (_wsSocket) {
    _wsSocket.close();
    _wsSocket = null;
  }
  _wsCallback = onEvent;
  const ws = new WebSocket(buildWebSocketUrl(`/ws/${sessionId}`));

  ws.onmessage = (e) => {
    if (e.data === "pong") return;
    try {
      _wsCallback?.(JSON.parse(e.data));
    } catch {
      // ignore malformed frames
    }
  };
  ws.onclose = () => {
    _wsSocket = null;
  };
  _wsSocket = ws;
  return ws;
}

export function disconnectWebSocket() {
  _wsSocket?.close();
  _wsSocket = null;
}

// ── Helpers ───────────────────────────────────────────────────────────────────

export function actionToMessageFields(action: ChatAction): Partial<ChatMessage> {
  if (!action?.trigger) return {};

  if (action.trigger === "download" && action.filename) {
    return { trigger: "download", filename: action.filename, fileTitle: action.title };
  }
  if (action.trigger === "clarify" && action.options?.length) {
    return { trigger: "clarify", options: action.options };
  }
  if (action.trigger === "quota_exceeded") {
    return { trigger: "quota_exceeded" };
  }
  if (action.trigger === "hitl_theme" && action.options?.length) {
    return { trigger: "hitl_theme", options: action.options };
  }
  if (action.trigger === "hitl_graph" && action.options?.length) {
    return { trigger: "hitl_graph", options: action.options };
  }
  return {};
}

/** Sheet + chart previews carried by a chat action or a session-state response. */
export function previewFrom(src: { preview?: SheetPreview; chart?: ChartData } | undefined): {
  sheet: SheetData | null;
  charts: ChartData[];
} {
  const p = src?.preview;
  return {
    sheet: p ? { title: p.title, columns: p.columns, rows: p.rows, totalRows: p.total_rows } : null,
    charts: src?.chart ? [src.chart] : [],
  };
}
