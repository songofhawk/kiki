import type {
  AdapterInfo,
  AppSettings,
  Artifact,
  AuthStatusResponse,
  BatchReassignTopicPayload,
  BatchReassignTopicResponse,
  ChatRequest,
  ChatResponse,
  DesktopControlMode,
  DesktopDisplayInfo,
  DesktopSession,
  DesktopSpaceInfo,
  DesktopStatusResponse,
  DirectoryBrowseResponse,
  GlobalWorkspace,
  HealthResponse,
  HitlRequest,
  KikiStatus,
  MemoryCategory,
  MemoryConsolidateResult,
  MemoryItem,
  MemorySearchResponse,
  Message,
  MessageAttachment,
  MessagePage,
  RawLogLine,
  ReassignTopicPayload,
  ReassignTopicResponse,
  ResumeRunPayload,
  ScheduledTask,
  ScheduledTaskCreatePayload,
  ScheduledTaskUpdatePayload,
  SessionRun,
  StepLog,
  Topic,
  TopicWorkspace,
  WorkspaceMount,
} from './types';

const API_BASE = '/api';

export const AUTH_UNAUTHORIZED_EVENT = 'kiki:auth-unauthorized';

function notifyUnauthorized(): void {
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent(AUTH_UNAUTHORIZED_EVENT));
  }
}

async function requestJson<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    credentials: 'same-origin',
    headers: {
      'Content-Type': 'application/json',
      ...(init?.headers ?? {}),
    },
    ...init,
  });

  if (!res.ok) {
    if (res.status === 401 && !path.startsWith('/auth/')) {
      notifyUnauthorized();
    }
    let detail = `HTTP ${res.status}`;
    try {
      const data = await res.json();
      detail = data?.detail || data?.message || detail;
    } catch {
      // ignore json parse error
    }
    throw new Error(detail);
  }

  return res.json() as Promise<T>;
}

export async function fetchAuthMe(): Promise<AuthStatusResponse> {
  return requestJson<AuthStatusResponse>('/auth/me', { cache: 'no-store' });
}

export async function loginWithPassword(
  username: string,
  password: string
): Promise<AuthStatusResponse> {
  return requestJson<AuthStatusResponse>('/auth/login', {
    method: 'POST',
    body: JSON.stringify({ username, password }),
  });
}

export async function logoutSession(): Promise<void> {
  await requestJson<{ ok: boolean }>('/auth/logout', {
    method: 'POST',
  });
}

export async function fetchHealth(): Promise<HealthResponse> {
  return requestJson<HealthResponse>('/health');
}

export async function fetchGlobalWorkspace(): Promise<GlobalWorkspace> {
  return requestJson<GlobalWorkspace>('/workspace', { cache: 'no-store' });
}

export async function browseDirectories(
  path?: string,
  showHidden = false
): Promise<DirectoryBrowseResponse> {
  const params = new URLSearchParams();
  if (path) params.set('path', path);
  if (showHidden) params.set('show_hidden', 'true');
  const qs = params.toString();
  return requestJson<DirectoryBrowseResponse>(`/workspace/browse${qs ? `?${qs}` : ''}`, {
    cache: 'no-store',
  });
}

export async function fetchTopicWorkspace(topicId: string): Promise<TopicWorkspace> {
  return requestJson<TopicWorkspace>(`/topics/${encodeURIComponent(topicId)}/workspace`, {
    cache: 'no-store',
  });
}

export async function addWorkspaceMount(payload: {
  scope: 'global' | 'topic';
  topic_id?: string | null;
  path: string;
  label?: string;
  is_primary?: boolean;
}): Promise<WorkspaceMount> {
  return requestJson<WorkspaceMount>('/workspace/mounts', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export async function updateWorkspaceMount(
  mountId: string,
  payload: { label?: string; is_primary?: boolean }
): Promise<WorkspaceMount> {
  return requestJson<WorkspaceMount>(`/workspace/mounts/${encodeURIComponent(mountId)}`, {
    method: 'PATCH',
    body: JSON.stringify(payload),
  });
}

export async function deleteWorkspaceMount(mountId: string): Promise<void> {
  const res = await fetch(`${API_BASE}/workspace/mounts/${encodeURIComponent(mountId)}`, {
    method: 'DELETE',
    credentials: 'same-origin',
  });
  if (!res.ok) {
    if (res.status === 401) {
      notifyUnauthorized();
    }
    let detail = `HTTP ${res.status}`;
    try {
      const data = await res.json();
      detail = data?.detail || data?.message || detail;
    } catch {
      // ignore
    }
    throw new Error(detail);
  }
}

export async function fetchAdapters(): Promise<AdapterInfo[]> {
  return requestJson<AdapterInfo[]>('/adapters');
}

export async function fetchAppSettings(): Promise<AppSettings> {
  return requestJson<AppSettings>('/settings', { cache: 'no-store' });
}

export async function updateAppSettings(payload: {
  default_agent?: string;
}): Promise<AppSettings> {
  return requestJson<AppSettings>('/settings', {
    method: 'PATCH',
    body: JSON.stringify(payload),
  });
}

export async function fetchTopics(): Promise<Topic[]> {
  const data = await requestJson<Topic[] | { topics: Topic[] }>('/topics');
  return Array.isArray(data) ? data : data.topics ?? [];
}

export async function createTopic(payload: {
  title: string;
  summary?: string;
}): Promise<Topic> {
  const data = await requestJson<Topic | { topic: Topic }>('/topics', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
  return 'topic' in data ? data.topic : data;
}

export async function updateTopic(
  topicId: string,
  payload: Partial<Pick<Topic, 'title' | 'summary' | 'status' | 'unread'>>
): Promise<Topic> {
  const data = await requestJson<Topic | { topic: Topic }>(
    `/topics/${encodeURIComponent(topicId)}`,
    {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }
  );
  return 'topic' in data ? data.topic : data;
}

export interface FetchMessagesOptions {
  topicId?: string | null;
  beforeId?: string | null;
  limit?: number;
}

export async function fetchMessagesPage(
  options: FetchMessagesOptions = {}
): Promise<MessagePage> {
  const params = new URLSearchParams();
  if (options.topicId) {
    params.set('topic_id', options.topicId);
  }
  if (options.beforeId) {
    params.set('before_id', options.beforeId);
  }
  if (typeof options.limit === 'number') {
    params.set('limit', String(options.limit));
  }
  const qs = params.toString();
  const data = await requestJson<Message[] | MessagePage>(
    `/messages${qs ? `?${qs}` : ''}`
  );
  if (Array.isArray(data)) {
    return { messages: data, has_more: false, next_cursor: null };
  }
  return {
    messages: data.messages ?? [],
    has_more: Boolean(data.has_more),
    next_cursor: data.next_cursor ?? null,
  };
}

export async function fetchActiveRuns(): Promise<SessionRun[]> {
  return requestJson<SessionRun[]>('/runs?active_only=true');
}

export async function uploadAttachment(
  file: File,
  options?: { topicId?: string | null; filename?: string }
): Promise<MessageAttachment> {
  const params = new URLSearchParams();
  const fname = options?.filename || file.name || 'attachment';
  params.set('filename', fname);
  if (options?.topicId) {
    params.set('topic_id', options.topicId);
  }
  const res = await fetch(`${API_BASE}/uploads?${params.toString()}`, {
    method: 'POST',
    credentials: 'same-origin',
    headers: {
      'Content-Type': file.type || 'application/octet-stream',
    },
    body: file,
  });

  if (!res.ok) {
    if (res.status === 401) {
      notifyUnauthorized();
    }
    let detail = `HTTP ${res.status}`;
    try {
      const data = await res.json();
      detail = data?.detail || data?.message || detail;
    } catch {
      // ignore json parse error
    }
    throw new Error(detail);
  }

  return res.json() as Promise<MessageAttachment>;
}

export async function sendChat(payload: ChatRequest): Promise<ChatResponse> {
  return requestJson<ChatResponse>('/chat', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export async function reassignMessageTopic(
  messageId: string,
  payload: ReassignTopicPayload
): Promise<ReassignTopicResponse> {
  return requestJson<ReassignTopicResponse>(
    `/messages/${encodeURIComponent(messageId)}/topic`,
    {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }
  );
}

export async function batchReassignMessageTopics(
  payload: BatchReassignTopicPayload
): Promise<BatchReassignTopicResponse> {
  return requestJson<BatchReassignTopicResponse>('/messages/batch-topic', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export async function fetchRun(runId: string): Promise<SessionRun> {
  const data = await requestJson<SessionRun | { run: SessionRun }>(
    `/runs/${encodeURIComponent(runId)}`
  );
  return 'run' in data ? data.run : data;
}

export async function resumeRun(
  runId: string,
  payload: ResumeRunPayload
): Promise<SessionRun> {
  const data = await requestJson<SessionRun | { run: SessionRun }>(
    `/runs/${encodeURIComponent(runId)}/resume`,
    {
      method: 'POST',
      body: JSON.stringify(payload),
    }
  );
  return 'run' in data ? data.run : data;
}

export async function cancelRun(runId: string): Promise<SessionRun> {
  const data = await requestJson<SessionRun | { run: SessionRun }>(
    `/runs/${encodeURIComponent(runId)}/cancel`,
    {
      method: 'POST',
    }
  );
  return 'run' in data ? data.run : data;
}

export async function retryRun(runId: string): Promise<SessionRun> {
  const data = await requestJson<SessionRun | { run: SessionRun }>(
    `/runs/${encodeURIComponent(runId)}/retry`,
    {
      method: 'POST',
    }
  );
  return 'run' in data ? data.run : data;
}

export interface SseEventHandlers {
  onOpen?: () => void;
  onError?: () => void;
  onKikiStatus?: (payload: { status: KikiStatus; reason?: string }) => void;
  onTopicCreated?: (payload: { topic: Topic }) => void;
  onTopicUpdated?: (payload: { topic: Topic }) => void;
  onMessageCreated?: (payload: { message: Message }) => void;
  onMessageUpdated?: (payload: { message: Message }) => void;
  onMessageDelta?: (payload: {
    message_id: string;
    topic_id: string;
    delta: string;
  }) => void;
  onMessageCompleted?: (payload: { message: Message }) => void;
  onRunCreated?: (payload: { run: SessionRun }) => void;
  onRunUpdated?: (payload: { run: SessionRun }) => void;
  onRunSteered?: (payload: {
    run_id: string;
    topic_id: string;
    message_id: string;
    content: string;
    run: SessionRun;
  }) => void;
  onStepLog?: (payload: { run_id: string; step_log: StepLog }) => void;
  onArtifactCreated?: (payload: { run_id: string; artifact: Artifact }) => void;
  onRawLog?: (payload: RawLogLine & { run_id: string }) => void;
  onHitlRequired?: (payload: HitlRequest & { run_id: string; topic_id: string }) => void;
  onToastNotification?: (payload: {
    topic_id: string;
    topic_title: string;
    run_id: string;
    summary: string;
  }) => void;
  onDesktopSessionUpdated?: (payload: {
    state: string;
    active: boolean;
    session?: DesktopSession | null;
    ended_session_id?: string | null;
  }) => void;
  onSettingsUpdated?: (payload: { settings: AppSettings }) => void;
  onScheduledTaskUpdated?: (payload: {
    action: 'created' | 'updated' | 'triggered' | 'deleted';
    task?: ScheduledTask;
    task_id?: string;
  }) => void;
}

export function connectEventStream(handlers: SseEventHandlers): () => void {
  let eventSource: EventSource | null = null;
  let reconnectTimer: number | null = null;
  let closed = false;
  let retryDelay = 1200;

  const parseAndDispatch = <T>(
    ev: MessageEvent,
    callback?: (payload: T) => void
  ) => {
    if (!callback) return;
    try {
      const parsed = JSON.parse(ev.data) as T;
      callback(parsed);
    } catch {
      // Ignore malformed frames
    }
  };

  const connect = () => {
    if (closed) return;
    eventSource = new EventSource(`${API_BASE}/events`);

    eventSource.onopen = () => {
      retryDelay = 1200;
      handlers.onOpen?.();
    };

    eventSource.onerror = () => {
      handlers.onError?.();
      if (eventSource) {
        eventSource.close();
        eventSource = null;
      }
      if (!closed) {
        reconnectTimer = window.setTimeout(() => {
          retryDelay = Math.min(retryDelay * 1.5, 10000);
          connect();
        }, retryDelay);
      }
    };

    eventSource.addEventListener('kiki_status', (e) =>
      parseAndDispatch(e as MessageEvent, handlers.onKikiStatus)
    );
    eventSource.addEventListener('topic_created', (e) =>
      parseAndDispatch(e as MessageEvent, handlers.onTopicCreated)
    );
    eventSource.addEventListener('topic_updated', (e) =>
      parseAndDispatch(e as MessageEvent, handlers.onTopicUpdated)
    );
    eventSource.addEventListener('message_created', (e) =>
      parseAndDispatch(e as MessageEvent, handlers.onMessageCreated)
    );
    eventSource.addEventListener('message_updated', (e) =>
      parseAndDispatch(e as MessageEvent, handlers.onMessageUpdated)
    );
    eventSource.addEventListener('message_delta', (e) =>
      parseAndDispatch(e as MessageEvent, handlers.onMessageDelta)
    );
    eventSource.addEventListener('message_completed', (e) =>
      parseAndDispatch(e as MessageEvent, handlers.onMessageCompleted)
    );
    eventSource.addEventListener('run_created', (e) =>
      parseAndDispatch(e as MessageEvent, handlers.onRunCreated)
    );
    eventSource.addEventListener('run_updated', (e) =>
      parseAndDispatch(e as MessageEvent, handlers.onRunUpdated)
    );
    eventSource.addEventListener('run_steered', (e) =>
      parseAndDispatch(e as MessageEvent, handlers.onRunSteered)
    );
    eventSource.addEventListener('step_log', (e) =>
      parseAndDispatch(e as MessageEvent, handlers.onStepLog)
    );
    eventSource.addEventListener('artifact_created', (e) =>
      parseAndDispatch(e as MessageEvent, handlers.onArtifactCreated)
    );
    eventSource.addEventListener('raw_log', (e) =>
      parseAndDispatch(e as MessageEvent, handlers.onRawLog)
    );
    eventSource.addEventListener('hitl_required', (e) =>
      parseAndDispatch(e as MessageEvent, handlers.onHitlRequired)
    );
    eventSource.addEventListener('toast_notification', (e) =>
      parseAndDispatch(e as MessageEvent, handlers.onToastNotification)
    );
    eventSource.addEventListener('desktop_session_updated', (e) =>
      parseAndDispatch(e as MessageEvent, handlers.onDesktopSessionUpdated)
    );
    eventSource.addEventListener('settings_updated', (e) =>
      parseAndDispatch(e as MessageEvent, handlers.onSettingsUpdated)
    );
    eventSource.addEventListener('scheduled_task_updated', (e) =>
      parseAndDispatch(e as MessageEvent, handlers.onScheduledTaskUpdated)
    );
  };

  connect();

  return () => {
    closed = true;
    if (reconnectTimer !== null) {
      window.clearTimeout(reconnectTimer);
    }
    if (eventSource) {
      eventSource.close();
      eventSource = null;
    }
  };
}

export async function fetchDesktopStatus(): Promise<DesktopStatusResponse> {
  return requestJson<DesktopStatusResponse>('/desktop/status', { cache: 'no-store' });
}

export async function startDesktopSession(payload: {
  control_mode?: DesktopControlMode;
  display_index?: number;
  fps?: number;
  quality?: number;
  max_width?: number;
  run_id?: string;
  topic_id?: string;
  reason?: string;
  instructions?: string;
  force?: boolean;
}): Promise<DesktopSession> {
  const data = await requestJson<{ session: DesktopSession }>('/desktop/sessions', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
  return data.session;
}

export async function updateDesktopSession(
  sessionId: string,
  payload: {
    control_mode?: DesktopControlMode;
    display_index?: number;
    fps?: number;
    quality?: number;
    max_width?: number;
  }
): Promise<DesktopSession> {
  const data = await requestJson<{ session: DesktopSession }>(
    `/desktop/sessions/${encodeURIComponent(sessionId)}`,
    {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }
  );
  return data.session;
}

export async function endDesktopSession(sessionId: string): Promise<void> {
  await requestJson<{ ok: boolean }>(
    `/desktop/sessions/${encodeURIComponent(sessionId)}`,
    { method: 'DELETE' }
  );
}

export async function fetchDesktopClipboard(sessionId: string): Promise<string> {
  const data = await requestJson<{ text: string }>(
    `/desktop/sessions/${encodeURIComponent(sessionId)}/clipboard`,
    { cache: 'no-store' }
  );
  return data.text ?? '';
}

export async function setDesktopClipboard(sessionId: string, text: string): Promise<void> {
  await requestJson<{ ok: boolean }>(
    `/desktop/sessions/${encodeURIComponent(sessionId)}/clipboard`,
    {
      method: 'POST',
      body: JSON.stringify({ text }),
    }
  );
}

export async function switchDesktopSpace(
  sessionId: string,
  payload: {
    target_index?: number;
    direction?: 'prev' | 'next';
    display_index?: number;
  }
): Promise<{ displays: DesktopDisplayInfo[]; spaces: DesktopSpaceInfo[] }> {
  return requestJson<{ ok: boolean; displays: DesktopDisplayInfo[]; spaces: DesktopSpaceInfo[] }>(
    `/desktop/sessions/${encodeURIComponent(sessionId)}/space`,
    {
      method: 'POST',
      body: JSON.stringify(payload),
    }
  );
}

export function buildDesktopWsUrl(sessionId: string, wsToken: string): string {
  const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  const params = new URLSearchParams({ token: wsToken, binary: '1', ack: '1' });
  return `${proto}//${window.location.host}${API_BASE}/desktop/sessions/${encodeURIComponent(
    sessionId
  )}/ws?${params.toString()}`;
}

export async function fetchMemories(category?: MemoryCategory): Promise<MemoryItem[]> {
  const params = new URLSearchParams();
  if (category) params.set('category', category);
  const qs = params.toString();
  return requestJson<MemoryItem[]>(`/memories${qs ? `?${qs}` : ''}`, { cache: 'no-store' });
}

export async function searchMemories(
  query: string,
  includeHistory = true
): Promise<MemorySearchResponse> {
  const params = new URLSearchParams({
    q: query,
    include_history: includeHistory ? 'true' : 'false',
  });
  return requestJson<MemorySearchResponse>(`/memories/search?${params.toString()}`, {
    cache: 'no-store',
  });
}

export async function createMemory(payload: {
  content: string;
  category: MemoryCategory;
  pinned?: boolean;
  source_topic_id?: string | null;
}): Promise<MemoryItem> {
  return requestJson<MemoryItem>('/memories', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export async function updateMemory(
  memoryId: string,
  payload: {
    content?: string;
    category?: MemoryCategory;
    pinned?: boolean;
    status?: 'active' | 'superseded' | 'deleted';
  }
): Promise<MemoryItem> {
  return requestJson<MemoryItem>(`/memories/${encodeURIComponent(memoryId)}`, {
    method: 'PATCH',
    body: JSON.stringify(payload),
  });
}

export async function deleteMemory(memoryId: string): Promise<void> {
  const res = await fetch(`${API_BASE}/memories/${encodeURIComponent(memoryId)}`, {
    method: 'DELETE',
    credentials: 'same-origin',
  });
  if (!res.ok) {
    if (res.status === 401) notifyUnauthorized();
    throw new Error(`HTTP ${res.status}`);
  }
}

export async function consolidateMemoriesNow(): Promise<MemoryConsolidateResult> {
  return requestJson<MemoryConsolidateResult>('/memories/consolidate', {
    method: 'POST',
  });
}

// ---------------------------------------------------------------------------
// Scheduled Tasks API
// ---------------------------------------------------------------------------

export async function fetchScheduledTasks(
  includeCompleted = true
): Promise<ScheduledTask[]> {
  const params = new URLSearchParams();
  params.set('include_completed', includeCompleted ? 'true' : 'false');
  return requestJson<ScheduledTask[]>(`/schedules?${params.toString()}`, {
    cache: 'no-store',
  });
}

export async function createScheduledTask(
  payload: ScheduledTaskCreatePayload
): Promise<ScheduledTask> {
  return requestJson<ScheduledTask>('/schedules', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export async function updateScheduledTask(
  taskId: string,
  payload: ScheduledTaskUpdatePayload
): Promise<ScheduledTask> {
  return requestJson<ScheduledTask>(`/schedules/${encodeURIComponent(taskId)}`, {
    method: 'PATCH',
    body: JSON.stringify(payload),
  });
}

export async function deleteScheduledTask(taskId: string): Promise<void> {
  const res = await fetch(`${API_BASE}/schedules/${encodeURIComponent(taskId)}`, {
    method: 'DELETE',
    credentials: 'same-origin',
  });
  if (!res.ok) {
    if (res.status === 401) notifyUnauthorized();
    throw new Error(`HTTP ${res.status}`);
  }
}

export async function triggerScheduledTaskNow(
  taskId: string
): Promise<{ task: ScheduledTask; run: SessionRun }> {
  return requestJson<{ task: ScheduledTask; run: SessionRun }>(
    `/schedules/${encodeURIComponent(taskId)}/run`,
    {
      method: 'POST',
    }
  );
}
