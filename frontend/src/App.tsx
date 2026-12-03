import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  ArrowLeft,
  Check,
  CornerUpLeft,
  File as FileIcon,
  FileCode2,
  FileText,
  FolderInput,
  FolderOpen,
  GitBranchPlus,
  Loader2,
  Lock,
  Menu,
  Monitor,
  Paperclip,
  Pin,
  RotateCcw,
  Send,
  Sparkles,
  X,
} from 'lucide-react';
import {
  AUTH_UNAUTHORIZED_EVENT,
  batchReassignMessageTopics,
  cancelRun,
  connectEventStream,
  createTopic,
  fetchActiveRuns,
  fetchAdapters,
  fetchAppSettings,
  fetchAuthMe,
  fetchHealth,
  fetchMessagesPage,
  fetchRun,
  fetchTopics,
  logoutSession,
  reassignMessageTopic,
  resumeRun,
  retryRun,
  sendChat,
  updateAppSettings,
  updateTopic,
  uploadAttachment,
} from './api';
import type {
  AdapterInfo,
  AuthStatusResponse,
  BatchReassignTopicPayload,
  DesktopTakeoverContext,
  HealthResponse,
  KikiStatus,
  Message,
  MessageAttachment,
  QuotedMessageSnapshot,
  RawLogLine,
  ReassignTopicPayload,
  ResumeRunPayload,
  SessionRun,
  ToastNotification,
  Topic,
} from './types';
import Sidebar from './components/Sidebar';
import LoginPage from './components/LoginPage';
import KikiAvatar, { type KikiPose } from './components/KikiAvatar';
import UnifiedMessageList from './components/UnifiedMessageList';
import LogDrawer from './components/LogDrawer';
import ToastContainer from './components/ToastContainer';
import WorkspaceModal from './components/WorkspaceModal';
import MemoryModal from './components/MemoryModal';
import ScheduledTasksModal from './components/ScheduledTasksModal';
import DesktopTakeoverModal from './components/DesktopTakeoverModal';
import ArtifactPreviewModal, {
  type ArtifactPreviewItem,
} from './components/ArtifactPreviewModal';

type PathOption = 'auto' | 'fast' | 'heavy';

const ALL_STREAM_KEY = '__all__';
const MESSAGE_PAGE_SIZE = 40;

interface PendingAttachment {
  localId: string;
  file: File;
  filename: string;
  sizeBytes: number;
  isImage: boolean;
  previewUrl: string | null;
  status: 'uploading' | 'ready' | 'error';
  uploaded?: MessageAttachment;
  error?: string;
}

function formatUploadSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function getAttachmentKey(ids?: string[] | null): string {
  if (!ids || ids.length === 0) return '';
  return [...ids].sort().join(',');
}

interface StreamPageState {
  messages: Message[];
  hasMore: boolean;
  nextCursor: string | null;
  loaded: boolean;
  loadingInitial: boolean;
  loadingOlder: boolean;
}

const EMPTY_STREAM: StreamPageState = {
  messages: [],
  hasMore: false,
  nextCursor: null,
  loaded: false,
  loadingInitial: false,
  loadingOlder: false,
};

function upsertTopic(list: Topic[], incoming: Topic): Topic[] {
  const idx = list.findIndex((t) => t.id === incoming.id);
  const next =
    idx >= 0
      ? list.map((t, i) => (i === idx ? { ...t, ...incoming } : t))
      : [incoming, ...list];
  return next.sort((a, b) => (b.updated_at || '').localeCompare(a.updated_at || ''));
}

function isMessageStreaming(msg: Message | undefined | null): boolean {
  if (!msg) return false;
  if (typeof msg.streaming === 'boolean') return msg.streaming;
  return Boolean(msg.metadata?.streaming);
}

function normalizeMessage(msg: Message): Message {
  const streaming = isMessageStreaming(msg);
  return msg.streaming === streaming ? msg : { ...msg, streaming };
}

function mergeMessage(existing: Message, incomingRaw: Message): Message {
  const incoming = normalizeMessage(incomingRaw);
  const existingStreaming = isMessageStreaming(existing);
  const incomingStreaming = isMessageStreaming(incoming);
  const incomingIsEmptyPlaceholder =
    incomingStreaming && !(incoming.content && incoming.content.length > 0);

  // Never let a stale empty streaming placeholder (e.g. from /api/chat HTTP response
  // or late message_created) wipe out already-streamed deltas or completed content.
  if (incomingIsEmptyPlaceholder && existing.content && existing.content.length > 0) {
    const alreadyCompleted =
      !existingStreaming && existing.metadata?.streaming === false;
    return {
      ...existing,
      topic: incoming.topic ?? existing.topic,
      session_run: incoming.session_run ?? existing.session_run,
      streaming: alreadyCompleted ? false : true,
    };
  }

  // If existing is already completed and incoming is still marked streaming (out-of-order),
  // keep completed content & state.
  const existingCompleted =
    !existingStreaming &&
    existing.metadata?.streaming === false &&
    Boolean(existing.content);
  if (existingCompleted && incomingStreaming) {
    return {
      ...existing,
      topic: incoming.topic ?? existing.topic,
      session_run: incoming.session_run ?? existing.session_run,
      streaming: false,
    };
  }

  return {
    ...existing,
    ...incoming,
    streaming: incomingStreaming,
    session_run: incoming.session_run ?? existing.session_run,
    topic: incoming.topic ?? existing.topic,
  };
}

function upsertMessage(list: Message[], incomingRaw: Message): Message[] {
  const incoming = normalizeMessage(incomingRaw);
  const idx = list.findIndex((m) => m.id === incoming.id);
  if (idx >= 0) {
    return list.map((m, i) => (i === idx ? mergeMessage(m, incoming) : m));
  }
  return [...list, incoming];
}

function upsertMessageChronological(list: Message[], incomingRaw: Message): Message[] {
  const incoming = normalizeMessage(incomingRaw);
  const idx = list.findIndex((m) => m.id === incoming.id);
  if (idx >= 0) {
    return list.map((m, i) => (i === idx ? mergeMessage(m, incoming) : m));
  }
  const incomingTs = incoming.created_at || '';
  const insertAt = list.findIndex((m) => (m.created_at || '') > incomingTs);
  if (insertAt < 0) {
    return [...list, incoming];
  }
  const next = list.slice();
  next.splice(insertAt, 0, incoming);
  return next;
}

function replaceOptimisticOrUpsert(
  list: Message[],
  tempId: string | undefined,
  incoming: Message
): Message[] {
  if (!tempId) {
    return upsertMessage(list, incoming);
  }
  const hasReal = list.some((m) => m.id === incoming.id);
  if (hasReal) {
    return upsertMessage(
      list.filter((m) => m.id !== tempId),
      incoming
    );
  }
  const tempIdx = list.findIndex((m) => m.id === tempId);
  if (tempIdx >= 0) {
    return list.map((m, i) =>
      i === tempIdx
        ? {
          ...incoming,
          session_run: incoming.session_run ?? m.session_run,
          topic: incoming.topic ?? m.topic,
        }
        : m
    );
  }
  return [...list, incoming];
}

function applyMessageCreatedToStreams(
  prev: Record<string, StreamPageState>,
  incoming: Message,
  tempId?: string
): Record<string, StreamPageState> {
  const next: Record<string, StreamPageState> = { ...prev };
  const targetKeys = new Set<string>([ALL_STREAM_KEY, incoming.topic_id]);

  for (const [key, stream] of Object.entries(prev)) {
    if (targetKeys.has(key)) {
      if (stream.loaded || stream.messages.length > 0) {
        next[key] = {
          ...stream,
          messages: replaceOptimisticOrUpsert(stream.messages, tempId, incoming),
        };
      }
    } else if (tempId && stream.messages.some((m) => m.id === tempId)) {
      next[key] = {
        ...stream,
        messages: stream.messages.filter((m) => m.id !== tempId),
      };
    }
  }
  return next;
}

function applyMessageUpdatedToStreams(
  prev: Record<string, StreamPageState>,
  incoming: Message
): Record<string, StreamPageState> {
  let changed = false;
  const next: Record<string, StreamPageState> = { ...prev };

  for (const [key, stream] of Object.entries(prev)) {
    if (!stream.loaded && stream.messages.length === 0) continue;

    if (key === ALL_STREAM_KEY) {
      if (stream.messages.some((m) => m.id === incoming.id)) {
        next[key] = {
          ...stream,
          messages: upsertMessage(stream.messages, incoming),
        };
        changed = true;
      }
      continue;
    }

    if (key === incoming.topic_id) {
      const exists = stream.messages.some((m) => m.id === incoming.id);
      if (exists) {
        next[key] = {
          ...stream,
          messages: upsertMessage(stream.messages, incoming),
        };
        changed = true;
      } else {
        const oldestTs = stream.messages[0]?.created_at || '';
        const incomingTs = incoming.created_at || '';
        if (!stream.hasMore || stream.messages.length === 0 || incomingTs >= oldestTs) {
          next[key] = {
            ...stream,
            messages: upsertMessageChronological(stream.messages, incoming),
          };
          changed = true;
        }
      }
    } else if (stream.messages.some((m) => m.id === incoming.id)) {
      next[key] = {
        ...stream,
        messages: stream.messages.filter((m) => m.id !== incoming.id),
      };
      changed = true;
    }
  }

  return changed ? next : prev;
}

function applyMessageDeltaToStreams(
  prev: Record<string, StreamPageState>,
  messageId: string,
  topicId: string,
  delta: string
): Record<string, StreamPageState> {
  const next: Record<string, StreamPageState> = { ...prev };
  const targetKeys = [ALL_STREAM_KEY, topicId];
  let changed = false;

  for (const key of targetKeys) {
    const stream = prev[key];
    if (!stream || (!stream.loaded && stream.messages.length === 0)) continue;
    const exists = stream.messages.some((m) => m.id === messageId);
    const updatedMessages = exists
      ? stream.messages.map((m) =>
        m.id === messageId
          ? { ...m, content: (m.content || '') + delta, streaming: true }
          : m
      )
      : [
        ...stream.messages,
        {
          id: messageId,
          topic_id: topicId,
          role: 'assistant' as const,
          content: delta,
          created_at: new Date().toISOString(),
          streaming: true,
        },
      ];
    next[key] = { ...stream, messages: updatedMessages };
    changed = true;
  }

  return changed ? next : prev;
}

function mergeRun(prev: SessionRun | undefined, incoming: SessionRun): SessionRun {
  if (!prev) return incoming;
  const incomingIsOlder =
    Boolean(incoming.updated_at && prev.updated_at) &&
    incoming.updated_at < prev.updated_at;
  const primary = incomingIsOlder ? prev : incoming;
  const secondary = incomingIsOlder ? incoming : prev;
  return {
    ...secondary,
    ...primary,
    step_logs:
      primary.step_logs && primary.step_logs.length > 0
        ? primary.step_logs
        : secondary.step_logs,
    artifacts:
      primary.artifacts && primary.artifacts.length > 0
        ? primary.artifacts
        : secondary.artifacts,
    raw_logs:
      primary.raw_logs && primary.raw_logs.length > 0
        ? primary.raw_logs
        : secondary.raw_logs,
    hitl_request:
      primary.status === 'waiting_input'
        ? primary.hitl_request ?? secondary.hitl_request
        : primary.hitl_request ?? null,
  };
}

interface KikiWorkspaceProps {
  authUsername?: string | null;
  onLogout?: () => Promise<void> | void;
}

const KikiWorkspace: React.FC<KikiWorkspaceProps> = ({
  authUsername = null,
  onLogout,
}) => {
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [adapters, setAdapters] = useState<AdapterInfo[]>([]);
  const [defaultAgentType, setDefaultAgentType] = useState<string>('auto');
  const defaultAgentTypeRef = useRef<string>('auto');
  defaultAgentTypeRef.current = defaultAgentType;
  const [selectedAgentType, setSelectedAgentType] = useState<string>('auto');
  const [savingDefaultAgent, setSavingDefaultAgent] = useState<boolean>(false);
  const [defaultAgentSavedFlash, setDefaultAgentSavedFlash] = useState<boolean>(false);
  const defaultAgentInitializedRef = useRef<boolean>(false);
  const defaultSavedTimerRef = useRef<number | null>(null);
  const [forceNewRun, setForceNewRun] = useState<boolean>(false);
  const [topics, setTopics] = useState<Topic[]>([]);
  const [streamsByKey, setStreamsByKey] = useState<Record<string, StreamPageState>>({
    [ALL_STREAM_KEY]: { ...EMPTY_STREAM, loadingInitial: true },
  });
  const streamsByKeyRef = useRef<Record<string, StreamPageState>>(streamsByKey);
  streamsByKeyRef.current = streamsByKey;
  const [runsById, setRunsById] = useState<Record<string, SessionRun>>({});
  const [rawLogsByRunId, setRawLogsByRunId] = useState<Record<string, RawLogLine[]>>({});

  const [focusTopicId, setFocusTopicId] = useState<string | null>(null);
  const focusTopicIdRef = useRef<string | null>(null);
  focusTopicIdRef.current = focusTopicId;

  const [serverKikiStatus, setServerKikiStatus] = useState<KikiStatus>('idle');
  const [sseConnected, setSseConnected] = useState(false);
  const [pendingSendCount, setPendingSendCount] = useState(0);
  const [inputText, setInputText] = useState('');
  const [pendingAttachments, setPendingAttachments] = useState<PendingAttachment[]>([]);
  const [isDraggingFiles, setIsDraggingFiles] = useState(false);
  const [quotedMessage, setQuotedMessage] = useState<Message | null>(null);
  const [pathOption] = useState<PathOption>('auto');
  const [showAllTopicTags, setShowAllTopicTags] = useState<boolean>(() => {
    try {
      return localStorage.getItem('kiki_show_all_topic_tags') === 'true';
    } catch {
      return false;
    }
  });
  // Tracks newly sent user messages that were just classified by the decision model
  // (messageId -> topicId) so their topic badge temporarily stays visible until Kiki outputs.
  const [recentlyRoutedMessageIds, setRecentlyRoutedMessageIds] = useState<
    Record<string, string>
  >({});
  const clearedRoutedMessageIdsRef = useRef<Set<string>>(new Set());
  const [errorBanner, setErrorBanner] = useState<string | null>(null);

  const [activeDrawerRunId, setActiveDrawerRunId] = useState<string | null>(null);
  const [workspaceModalOpen, setWorkspaceModalOpen] = useState(false);
  const [memoryModalOpen, setMemoryModalOpen] = useState(false);
  const [schedulesModalOpen, setSchedulesModalOpen] = useState(false);
  const [schedulesRefreshSignal, setSchedulesRefreshSignal] = useState(0);
  const [workspaceTargetTopic, setWorkspaceTargetTopic] = useState<Topic | null>(null);
  const [desktopModalOpen, setDesktopModalOpen] = useState(false);
  const [desktopContext, setDesktopContext] = useState<DesktopTakeoverContext | null>(null);
  const [desktopSessionActive, setDesktopSessionActive] = useState(false);
  const [artifactPreview, setArtifactPreview] = useState<{
    items: ArtifactPreviewItem[];
    index: number;
  } | null>(null);
  const [toasts, setToasts] = useState<ToastNotification[]>([]);
  const [mobileSidebarOpen, setMobileSidebarOpen] = useState(false);
  const [selectionMode, setSelectionMode] = useState(false);
  const [selectedMessageIds, setSelectedMessageIds] = useState<Set<string>>(new Set());
  const [batchBusy, setBatchBusy] = useState(false);
  const [batchMoveOpen, setBatchMoveOpen] = useState(false);
  const [batchSplitOpen, setBatchSplitOpen] = useState(false);
  const [batchSplitTitle, setBatchSplitTitle] = useState('');

  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const pendingAttachmentsRef = useRef<PendingAttachment[]>([]);
  pendingAttachmentsRef.current = pendingAttachments;
  const lastSelectedMsgIdRef = useRef<string | null>(null);
  const pendingOptimisticRef = useRef<
    Array<{
      tempId: string;
      content: string;
      attachmentKey: string;
      focusTopicId: string | null;
    }>
  >([]);
  const loadingInitialKeysRef = useRef<Set<string>>(new Set());
  const loadingOlderKeysRef = useRef<Set<string>>(new Set());

  const markRecentlyRoutedMessage = useCallback(
    (messageId: string, topicId: string) => {
      if (clearedRoutedMessageIdsRef.current.has(messageId)) return;
      setRecentlyRoutedMessageIds((prev) => {
        if (prev[messageId] === topicId) return prev;
        return { ...prev, [messageId]: topicId };
      });
    },
    []
  );

  const clearRecentlyRoutedForReply = useCallback(
    (opts: {
      replyToMessageId?: string | null;
      topicId?: string | null;
      clearTopic?: boolean;
    }) => {
      const { replyToMessageId, topicId, clearTopic = false } = opts;
      if (replyToMessageId) {
        clearedRoutedMessageIdsRef.current.add(replyToMessageId);
      }
      setRecentlyRoutedMessageIds((prev) => {
        const entries = Object.entries(prev);
        if (entries.length === 0) return prev;

        let changed = false;
        const next: Record<string, string> = {};
        const hasExactReplyTarget = Boolean(
          replyToMessageId &&
            Object.prototype.hasOwnProperty.call(prev, replyToMessageId)
        );

        for (const [msgId, msgTopicId] of entries) {
          const shouldClear = clearTopic
            ? msgId === replyToMessageId ||
              Boolean(topicId && msgTopicId === topicId)
            : hasExactReplyTarget
              ? msgId === replyToMessageId
              : Boolean(topicId && msgTopicId === topicId);
          if (shouldClear) {
            clearedRoutedMessageIdsRef.current.add(msgId);
            changed = true;
          } else {
            next[msgId] = msgTopicId;
          }
        }
        return changed ? next : prev;
      });
    },
    []
  );

  const hydrateRunsFromMessages = useCallback((msgs: Message[]) => {
    const found: SessionRun[] = [];
    for (const msg of msgs) {
      if (msg.session_run) {
        found.push(msg.session_run);
      }
    }
    if (found.length === 0) return;
    setRunsById((prev) => {
      const next = { ...prev };
      for (const run of found) {
        next[run.id] = mergeRun(prev[run.id], run);
      }
      return next;
    });
  }, []);

  const loadStreamFirstPage = useCallback(
    async (topicId: string | null) => {
      const viewKey = topicId ?? ALL_STREAM_KEY;
      if (loadingInitialKeysRef.current.has(viewKey)) return;
      loadingInitialKeysRef.current.add(viewKey);

      setStreamsByKey((prev) => ({
        ...prev,
        [viewKey]: {
          ...(prev[viewKey] ?? EMPTY_STREAM),
          loadingInitial: true,
        },
      }));

      try {
        const page = await fetchMessagesPage({
          topicId,
          limit: MESSAGE_PAGE_SIZE,
        });
        hydrateRunsFromMessages(page.messages);
        setStreamsByKey((prev) => {
          const current = prev[viewKey];
          const existingById = new Map<string, Message>(
            (current?.messages ?? []).map((m) => [m.id, m])
          );
          let merged = page.messages.map((fetched) => {
            const existing = existingById.get(fetched.id);
            return existing ? mergeMessage(existing, fetched) : normalizeMessage(fetched);
          });
          if (current && current.messages.length > 0) {
            const fetchedIds = new Set(page.messages.map((m) => m.id));
            const liveTail = current.messages.filter(
              (m) => !fetchedIds.has(m.id) && (isMessageStreaming(m) || m.metadata?.optimistic)
            );
            if (liveTail.length > 0) {
              merged = [...merged, ...liveTail];
            }
          }
          return {
            ...prev,
            [viewKey]: {
              messages: merged,
              hasMore: page.has_more,
              nextCursor: page.next_cursor,
              loaded: true,
              loadingInitial: false,
              loadingOlder: false,
            },
          };
        });
      } catch (err) {
        setStreamsByKey((prev) => ({
          ...prev,
          [viewKey]: {
            ...(prev[viewKey] ?? EMPTY_STREAM),
            loadingInitial: false,
          },
        }));
        setErrorBanner(
          err instanceof Error ? err.message : '加载消息历史失败，请检查后端服务是否已启动'
        );
      } finally {
        loadingInitialKeysRef.current.delete(viewKey);
      }
    },
    [hydrateRunsFromMessages]
  );

  const handleLoadOlder = useCallback(async () => {
    const topicId = focusTopicIdRef.current;
    const viewKey = topicId ?? ALL_STREAM_KEY;
    const current = streamsByKeyRef.current[viewKey];
    if (
      !current ||
      !current.loaded ||
      !current.hasMore ||
      !current.nextCursor ||
      loadingOlderKeysRef.current.has(viewKey)
    ) {
      return;
    }

    const cursor = current.nextCursor;
    loadingOlderKeysRef.current.add(viewKey);
    setStreamsByKey((prev) => {
      const existing = prev[viewKey];
      if (!existing) return prev;
      return {
        ...prev,
        [viewKey]: { ...existing, loadingOlder: true },
      };
    });

    try {
      const page = await fetchMessagesPage({
        topicId,
        beforeId: cursor,
        limit: MESSAGE_PAGE_SIZE,
      });
      hydrateRunsFromMessages(page.messages);
      setStreamsByKey((prev) => {
        const existing = prev[viewKey];
        if (!existing) return prev;
        const existingIds = new Set(existing.messages.map((m) => m.id));
        const uniqueOlder = page.messages.filter((m) => !existingIds.has(m.id));
        return {
          ...prev,
          [viewKey]: {
            ...existing,
            messages: [...uniqueOlder, ...existing.messages],
            hasMore: page.has_more,
            nextCursor: page.next_cursor,
            loadingOlder: false,
          },
        };
      });
    } catch (err) {
      setStreamsByKey((prev) => {
        const existing = prev[viewKey];
        if (!existing) return prev;
        return {
          ...prev,
          [viewKey]: { ...existing, loadingOlder: false },
        };
      });
      setErrorBanner(
        err instanceof Error ? err.message : '加载更早的消息失败，请重试'
      );
    } finally {
      loadingOlderKeysRef.current.delete(viewKey);
    }
  }, [hydrateRunsFromMessages]);

  const pushToast = useCallback(
    (payload: {
      topic_id: string;
      topic_title: string;
      run_id: string;
      summary: string;
    }) => {
      const id = `${payload.run_id}-${Date.now()}`;
      const toast: ToastNotification = {
        id,
        ...payload,
        created_at: Date.now(),
      };
      setToasts((prev) => [toast, ...prev].slice(0, 4));
      window.setTimeout(() => {
        setToasts((prev) => prev.filter((t) => t.id !== id));
      }, 3500);
    },
    []
  );

  const dismissToast = useCallback((toastId: string) => {
    setToasts((prev) => prev.filter((t) => t.id !== toastId));
  }, []);

  // Hydrate initial state (latest page of All Stream + active runs)
  const loadInitialData = useCallback(async () => {
    loadingInitialKeysRef.current.add(ALL_STREAM_KEY);
    try {
      const [healthRes, adaptersRes, settingsRes, topicsRes, activeRunsRes, messagesPage] =
        await Promise.all([
          fetchHealth().catch(() => null),
          fetchAdapters().catch(() => []),
          fetchAppSettings().catch(() => null),
          fetchTopics(),
          fetchActiveRuns().catch(() => []),
          fetchMessagesPage({ limit: MESSAGE_PAGE_SIZE }),
        ]);
      if (healthRes) setHealth(healthRes);
      if (adaptersRes.length > 0) setAdapters(adaptersRes);
      if (settingsRes?.default_agent) {
        setDefaultAgentType(settingsRes.default_agent);
        if (!defaultAgentInitializedRef.current) {
          defaultAgentInitializedRef.current = true;
          setSelectedAgentType(settingsRes.default_agent);
        }
      }
      setTopics(topicsRes);

      setStreamsByKey((prev) => {
        const current = prev[ALL_STREAM_KEY];
        const existingById = new Map<string, Message>(
          (current?.messages ?? []).map((m) => [m.id, m])
        );
        let merged = messagesPage.messages.map((fetched) => {
          const existing = existingById.get(fetched.id);
          return existing ? mergeMessage(existing, fetched) : normalizeMessage(fetched);
        });
        if (current && current.messages.length > 0) {
          const fetchedIds = new Set(messagesPage.messages.map((m) => m.id));
          const liveTail = current.messages.filter(
            (m) => !fetchedIds.has(m.id) && (isMessageStreaming(m) || m.metadata?.optimistic)
          );
          if (liveTail.length > 0) {
            merged = [...merged, ...liveTail];
          }
        }
        return {
          ...prev,
          [ALL_STREAM_KEY]: {
            messages: merged,
            hasMore: messagesPage.has_more,
            nextCursor: messagesPage.next_cursor,
            loaded: true,
            loadingInitial: false,
            loadingOlder: false,
          },
        };
      });

      setRunsById((prev) => {
        const next = { ...prev };
        for (const msg of messagesPage.messages) {
          if (msg.session_run) {
            next[msg.session_run.id] = mergeRun(next[msg.session_run.id], msg.session_run);
          }
        }
        for (const run of activeRunsRes) {
          next[run.id] = mergeRun(next[run.id], run);
        }
        return next;
      });
    } catch (err) {
      setStreamsByKey((prev) => ({
        ...prev,
        [ALL_STREAM_KEY]: {
          ...(prev[ALL_STREAM_KEY] ?? EMPTY_STREAM),
          loadingInitial: false,
        },
      }));
      setErrorBanner(
        err instanceof Error ? err.message : '加载初始数据失败，请检查后端服务是否已启动'
      );
    } finally {
      loadingInitialKeysRef.current.delete(ALL_STREAM_KEY);
    }
  }, []);

  useEffect(() => {
    loadInitialData();
  }, [loadInitialData]);

  // Subscribe to global SSE event stream
  useEffect(() => {
    let wasDisconnected = false;
    const disconnect = connectEventStream({
      onOpen: () => {
        setSseConnected(true);
        setErrorBanner(null);
        if (wasDisconnected) {
          wasDisconnected = false;
          fetchTopics()
            .then((list) => setTopics(list))
            .catch(() => { });
          fetchActiveRuns()
            .then((runs) => {
              setRunsById((prev) => {
                const next = { ...prev };
                for (const run of runs) {
                  next[run.id] = mergeRun(next[run.id], run);
                }
                return next;
              });
            })
            .catch(() => { });
          void loadStreamFirstPage(focusTopicIdRef.current);
        }
      },
      onError: () => {
        wasDisconnected = true;
        setSseConnected(false);
      },
      onKikiStatus: ({ status }) => {
        setServerKikiStatus(status);
      },
      onTopicCreated: ({ topic }) => {
        setTopics((prev) => upsertTopic(prev, topic));
      },
      onTopicUpdated: ({ topic }) => {
        if (focusTopicIdRef.current === topic.id && topic.unread) {
          setTopics((prev) => upsertTopic(prev, { ...topic, unread: false }));
          updateTopic(topic.id, { unread: false }).catch(() => { });
        } else {
          setTopics((prev) => upsertTopic(prev, topic));
        }
      },
      onMessageCreated: ({ message }) => {
        if (message.role === 'user') {
          const incomingAttKey = getAttachmentKey(
            Array.isArray(message.metadata?.attachments)
              ? message.metadata.attachments.map((a) => a.id)
              : []
          );
          let matchIdx = pendingOptimisticRef.current.findIndex(
            (item) =>
              item.content === message.content &&
              item.attachmentKey === incomingAttKey &&
              item.focusTopicId === message.topic_id
          );
          if (matchIdx < 0) {
            matchIdx = pendingOptimisticRef.current.findIndex(
              (item) =>
                item.content === message.content &&
                item.attachmentKey === incomingAttKey &&
                item.focusTopicId === null
            );
          }
          if (matchIdx < 0) {
            matchIdx = pendingOptimisticRef.current.findIndex(
              (item) =>
                item.content === message.content &&
                item.attachmentKey === incomingAttKey
            );
          }
          if (matchIdx >= 0) {
            const [matched] = pendingOptimisticRef.current.splice(matchIdx, 1);
            if (matched.focusTopicId === null) {
              markRecentlyRoutedMessage(message.id, message.topic_id);
            }
            setStreamsByKey((prev) =>
              applyMessageCreatedToStreams(prev, message, matched.tempId)
            );
          } else {
            setStreamsByKey((prev) => applyMessageCreatedToStreams(prev, message));
          }
        } else {
          setStreamsByKey((prev) => applyMessageCreatedToStreams(prev, message));
          if (
            message.role === 'assistant' &&
            !isMessageStreaming(message) &&
            Boolean(message.content?.trim())
          ) {
            clearRecentlyRoutedForReply({
              replyToMessageId:
                typeof message.metadata?.reply_to === 'string'
                  ? message.metadata.reply_to
                  : null,
              topicId: message.topic_id,
            });
          }
        }
        if (message.session_run) {
          setRunsById((prev) => ({
            ...prev,
            [message.session_run!.id]: mergeRun(
              prev[message.session_run!.id],
              message.session_run!
            ),
          }));
        }
      },
      onMessageDelta: ({ message_id, topic_id, delta }) => {
        setStreamsByKey((prev) =>
          applyMessageDeltaToStreams(prev, message_id, topic_id, delta)
        );
      },
      onMessageCompleted: ({ message }) => {
        setStreamsByKey((prev) =>
          applyMessageCreatedToStreams(prev, { ...message, streaming: false })
        );
        if (message.role === 'assistant') {
          clearRecentlyRoutedForReply({
            replyToMessageId:
              typeof message.metadata?.reply_to === 'string'
                ? message.metadata.reply_to
                : null,
            topicId: message.topic_id,
          });
        }
      },
      onMessageUpdated: ({ message }) => {
        setStreamsByKey((prev) => applyMessageUpdatedToStreams(prev, message));
        if (message.role === 'user') {
          setRecentlyRoutedMessageIds((prev) =>
            Object.prototype.hasOwnProperty.call(prev, message.id) &&
            prev[message.id] !== message.topic_id
              ? { ...prev, [message.id]: message.topic_id }
              : prev
          );
        } else if (
          message.role === 'assistant' &&
          !isMessageStreaming(message) &&
          Boolean(message.content?.trim())
        ) {
          clearRecentlyRoutedForReply({
            replyToMessageId:
              typeof message.metadata?.reply_to === 'string'
                ? message.metadata.reply_to
                : null,
            topicId: message.topic_id,
          });
        }
      },
      onRunCreated: ({ run }) => {
        setRunsById((prev) => ({
          ...prev,
          [run.id]: mergeRun(prev[run.id], run),
        }));
        // Ensure trigger message points to this run across all loaded streams
        if (run.trigger_message_id) {
          setStreamsByKey((prev) => {
            let changed = false;
            const next: Record<string, StreamPageState> = { ...prev };
            for (const [key, stream] of Object.entries(prev)) {
              if (
                stream.messages.some(
                  (m) =>
                    m.id === run.trigger_message_id &&
                    m.session_run?.id !== run.id
                )
              ) {
                next[key] = {
                  ...stream,
                  messages: stream.messages.map((m) =>
                    m.id === run.trigger_message_id &&
                    m.session_run?.id !== run.id
                      ? {
                          ...m,
                          metadata: {
                            ...(m.metadata ?? {}),
                            session_run_id: run.id,
                          },
                          session_run: run,
                        }
                      : m
                  ),
                };
                changed = true;
              }
            }
            return changed ? next : prev;
          });
        }
        fetchTopics()
          .then((list) => setTopics(list))
          .catch(() => { });
      },
      onRunUpdated: ({ run }) => {
        setRunsById((prev) => ({
          ...prev,
          [run.id]: mergeRun(prev[run.id], run),
        }));
        if (
          run.status === 'completed' ||
          run.status === 'failed' ||
          run.status === 'cancelled'
        ) {
          clearRecentlyRoutedForReply({
            replyToMessageId: run.trigger_message_id,
            topicId: run.topic_id,
            clearTopic: true,
          });
          fetchTopics()
            .then((list) =>
              setTopics(
                list.map((t) =>
                  t.id === focusTopicIdRef.current && t.unread
                    ? { ...t, unread: false }
                    : t
                )
              )
            )
            .catch(() => { });
        }
      },
      onRunSteered: ({ run }) => {
        if (run) {
          setRunsById((prev) => ({
            ...prev,
            [run.id]: mergeRun(prev[run.id], run),
          }));
        }
      },
      onStepLog: ({ run_id, step_log }) => {
        setRunsById((prev) => {
          const existing = prev[run_id];
          if (!existing) return prev;
          const logs = existing.step_logs ?? [];
          const idx = logs.findIndex((s) => s.id === step_log.id);
          const nextLogs =
            idx >= 0
              ? logs.map((s, i) => (i === idx ? step_log : s))
              : [...logs, step_log];
          return {
            ...prev,
            [run_id]: {
              ...existing,
              step_logs: nextLogs,
            },
          };
        });
      },
      onArtifactCreated: ({ run_id, artifact }) => {
        setRunsById((prev) => {
          const existing = prev[run_id];
          if (!existing) return prev;
          const arts = existing.artifacts ?? [];
          if (arts.some((a) => a.id === artifact.id)) return prev;
          return {
            ...prev,
            [run_id]: {
              ...existing,
              artifacts: [...arts, artifact],
            },
          };
        });
      },
      onRawLog: (payload) => {
        const { run_id, ...line } = payload;
        setRawLogsByRunId((prev) => {
          const list = prev[run_id] ?? [];
          const next = [...list, line];
          return {
            ...prev,
            [run_id]: next.length > 1000 ? next.slice(-1000) : next,
          };
        });
      },
      onHitlRequired: (payload) => {
        setRunsById((prev) => {
          const existing = prev[payload.run_id];
          if (!existing) return prev;
          return {
            ...prev,
            [payload.run_id]: {
              ...existing,
              status: 'waiting_input',
              hitl_request: payload,
            },
          };
        });
      },
      onToastNotification: (payload) => {
        if (focusTopicIdRef.current === payload.topic_id) {
          setTopics((prev) =>
            prev.map((t) =>
              t.id === payload.topic_id ? { ...t, unread: false } : t
            )
          );
          updateTopic(payload.topic_id, { unread: false }).catch(() => { });
          return;
        }
        pushToast(payload);
        setTopics((prev) =>
          prev.map((t) =>
            t.id === payload.topic_id ? { ...t, unread: true } : t
          )
        );
      },
      onDesktopSessionUpdated: (payload) => {
        setDesktopSessionActive(Boolean(payload.active));
      },
      onSettingsUpdated: ({ settings }) => {
        if (!settings?.default_agent) return;
        const prevDefault = defaultAgentTypeRef.current;
        setDefaultAgentType(settings.default_agent);
        setSelectedAgentType((current) =>
          current === prevDefault ? settings.default_agent : current
        );
      },
      onScheduledTaskUpdated: () => {
        setSchedulesRefreshSignal((n) => n + 1);
      },
    });

    return disconnect;
  }, [
    pushToast,
    loadStreamFirstPage,
    markRecentlyRoutedMessage,
    clearRecentlyRoutedForReply,
  ]);

  const topicsById = useMemo(() => {
    const map: Record<string, Topic> = {};
    for (const t of topics) {
      map[t.id] = t;
    }
    return map;
  }, [topics]);

  const currentViewKey = focusTopicId ?? ALL_STREAM_KEY;
  const currentStream = streamsByKey[currentViewKey] ?? EMPTY_STREAM;
  const visibleMessages = currentStream.messages;

  const focusedTopic = focusTopicId ? topicsById[focusTopicId] ?? null : null;

  const hasStreamingMessage = useMemo(
    () =>
      Object.values(streamsByKey).some((stream) =>
        stream.messages.some((m) => isMessageStreaming(m))
      ),
    [streamsByKey]
  );

  const hasPendingSends = pendingSendCount > 0;

  const activeRunCount = useMemo(
    () =>
      Object.values(runsById).filter(
        (r) =>
          r.status === 'queued' ||
          r.status === 'running' ||
          r.status === 'waiting_input'
      ).length,
    [runsById]
  );

  const activeRunInContext = useMemo(() => {
    const activeRuns = Object.values(runsById).filter(
      (r) =>
        r.status === 'queued' ||
        r.status === 'running' ||
        r.status === 'waiting_input'
    );
    if (activeRuns.length === 0) return null;
    const targetTopicId = quotedMessage?.topic_id ?? focusTopicId;
    if (targetTopicId) {
      return activeRuns.find((r) => r.topic_id === targetTopicId) ?? null;
    }
    return activeRuns[activeRuns.length - 1] ?? null;
  }, [runsById, focusTopicId, quotedMessage]);

  useEffect(() => {
    if (!activeRunInContext && forceNewRun) {
      setForceNewRun(false);
    }
  }, [activeRunInContext, forceNewRun]);

  const globalKikiStatus: KikiStatus = useMemo(() => {
    const allRuns = Object.values(runsById);
    if (allRuns.some((r) => r.status === 'waiting_input')) {
      return 'waiting_input';
    }
    if (hasPendingSends || hasStreamingMessage || serverKikiStatus === 'thinking') {
      return 'thinking';
    }
    if (allRuns.some((r) => r.status === 'running' || r.status === 'queued')) {
      return 'running';
    }
    return serverKikiStatus;
  }, [runsById, hasPendingSends, hasStreamingMessage, serverKikiStatus]);

  // Compute which Kiki animations are currently visible in the main stream / toast
  // so the bottom-left companion Kiki NEVER performs the exact same animation at the same time.
  const { companionPose, companionCaption } = useMemo((): {
    companionPose: KikiPose | undefined;
    companionCaption: string | null;
  } => {
    const usedInMainView = new Set<KikiPose>();

    if (hasPendingSends || toasts.length > 0) {
      usedInMainView.add('delivering');
    }
    if (visibleMessages.some((m) => isMessageStreaming(m))) {
      usedInMainView.add('thinking');
    }

    const seenRunIds = new Set<string>();
    for (const msg of visibleMessages) {
      const rId =
        msg.session_run?.id ??
        (typeof msg.metadata?.session_run_id === 'string'
          ? msg.metadata.session_run_id
          : undefined);
      const run = rId ? runsById[rId] ?? msg.session_run ?? null : msg.session_run ?? null;
      if (!run || seenRunIds.has(run.id)) continue;
      seenRunIds.add(run.id);
      if (run.status === 'queued') usedInMainView.add('delivering');
      if (run.status === 'running') usedInMainView.add('working');
      if (run.status === 'waiting_input') usedInMainView.add('waiting_input');
    }

    const pickDistinct = (candidates: KikiPose[]): KikiPose =>
      candidates.find((p) => !usedInMainView.has(p)) ?? 'idle';

    switch (globalKikiStatus) {
      case 'waiting_input': {
        if (!usedInMainView.has('waiting_input')) {
          return { companionPose: 'waiting_input', companionCaption: '其他话题等你拍板！' };
        }
        return {
          companionPose: pickDistinct(['thinking', 'idle']),
          companionCaption: '等你拍板确认中...',
        };
      }
      case 'thinking': {
        if (hasPendingSends) {
          return {
            companionPose: pickDistinct(['thinking', 'idle']),
            companionCaption:
              pendingSendCount > 1
                ? `并行分流 ${pendingSendCount} 条消息中...`
                : '歪头判断话题分流中...',
          };
        }
        if (usedInMainView.has('thinking')) {
          return {
            companionPose: 'idle',
            companionCaption: '前台轻聊回复中...',
          };
        }
        return { companionPose: 'thinking', companionCaption: '歪头思考分流中...' };
      }
      case 'running': {
        if (!usedInMainView.has('working')) {
          return {
            companionPose: 'working',
            companionCaption:
              activeRunCount > 1
                ? `后台并行处理 ${activeRunCount} 个任务...`
                : '后台敲键盘干活中...',
          };
        }
        return {
          companionPose: pickDistinct(['delivering', 'thinking', 'idle']),
          companionCaption:
            activeRunCount > 1
              ? `后台并行盯梢 ${activeRunCount} 个任务...`
              : '后台跑腿盯梢中...',
        };
      }
      case 'idle':
      default:
        return { companionPose: undefined, companionCaption: null };
    }
  }, [
    visibleMessages,
    runsById,
    hasPendingSends,
    pendingSendCount,
    activeRunCount,
    toasts.length,
    globalKikiStatus,
  ]);

  const handleSelectTopic = useCallback(
    async (topicId: string) => {
      setFocusTopicId(topicId);
      setMobileSidebarOpen(false);
      const target = topics.find((t) => t.id === topicId);
      if (target?.unread) {
        setTopics((prev) =>
          prev.map((t) => (t.id === topicId ? { ...t, unread: false } : t))
        );
        updateTopic(topicId, { unread: false }).catch(() => { });
      }
      if (!streamsByKeyRef.current[topicId]?.loaded) {
        void loadStreamFirstPage(topicId);
      }
    },
    [topics, loadStreamFirstPage]
  );

  const handleSelectAllStream = useCallback(() => {
    setFocusTopicId(null);
    setMobileSidebarOpen(false);
    if (!streamsByKeyRef.current[ALL_STREAM_KEY]?.loaded) {
      void loadStreamFirstPage(null);
    }
  }, [loadStreamFirstPage]);

  const handleCreateTopic = useCallback(async (title: string) => {
    try {
      const created = await createTopic({ title });
      setTopics((prev) => upsertTopic(prev, created));
      setStreamsByKey((prev) => ({
        ...prev,
        [created.id]: {
          messages: [],
          hasMore: false,
          nextCursor: null,
          loaded: true,
          loadingInitial: false,
          loadingOlder: false,
        },
      }));
      setFocusTopicId(created.id);
    } catch (err) {
      setErrorBanner(err instanceof Error ? err.message : '创建话题失败');
    }
  }, []);

  const handleRenameTopic = useCallback(async (topicId: string, title: string) => {
    try {
      const updated = await updateTopic(topicId, { title });
      setTopics((prev) => upsertTopic(prev, updated));
    } catch (err) {
      setErrorBanner(err instanceof Error ? err.message : '重命名话题失败');
    }
  }, []);

  const handleArchiveTopic = useCallback(async (topicId: string) => {
    try {
      const updated = await updateTopic(topicId, { status: 'archived' });
      setTopics((prev) => upsertTopic(prev, updated));
      if (focusTopicIdRef.current === topicId) {
        setFocusTopicId(null);
      }
    } catch (err) {
      setErrorBanner(err instanceof Error ? err.message : '归档话题失败');
    }
  }, []);

  useEffect(() => {
    return () => {
      if (defaultSavedTimerRef.current !== null) {
        window.clearTimeout(defaultSavedTimerRef.current);
      }
    };
  }, []);

  const handleSaveDefaultAgent = useCallback(
    async (agentType: string) => {
      if (savingDefaultAgent) return;
      setSavingDefaultAgent(true);
      setErrorBanner(null);
      try {
        const updated = await updateAppSettings({ default_agent: agentType });
        setDefaultAgentType(updated.default_agent);
        setSelectedAgentType(updated.default_agent);
        setDefaultAgentSavedFlash(true);
        if (defaultSavedTimerRef.current !== null) {
          window.clearTimeout(defaultSavedTimerRef.current);
        }
        defaultSavedTimerRef.current = window.setTimeout(() => {
          setDefaultAgentSavedFlash(false);
          defaultSavedTimerRef.current = null;
        }, 2000);
      } catch (err) {
        setErrorBanner(
          err instanceof Error ? err.message : '保存默认执行引擎失败'
        );
      } finally {
        setSavingDefaultAgent(false);
      }
    },
    [savingDefaultAgent]
  );

  useEffect(() => {
    return () => {
      for (const item of pendingAttachmentsRef.current) {
        if (item.previewUrl) {
          URL.revokeObjectURL(item.previewUrl);
        }
      }
    };
  }, []);

  const uploadSinglePending = useCallback(
    async (localId: string, file: File, filename: string) => {
      try {
        const uploaded = await uploadAttachment(file, {
          topicId: focusTopicIdRef.current,
          filename,
        });
        setPendingAttachments((prev) =>
          prev.map((item) =>
            item.localId === localId
              ? { ...item, status: 'ready', uploaded, error: undefined }
              : item
          )
        );
      } catch (err) {
        const msg = err instanceof Error ? err.message : '附件上传失败';
        setPendingAttachments((prev) =>
          prev.map((item) =>
            item.localId === localId
              ? { ...item, status: 'error', error: msg }
              : item
          )
        );
      }
    },
    []
  );

  const enqueueAttachmentFiles = useCallback(
    (files: FileList | File[]) => {
      const list = Array.from(files);
      if (list.length === 0) return;
      const added: PendingAttachment[] = list.map((file, idx) => {
        const isImage =
          file.type.startsWith('image/') ||
          /\.(png|jpe?g|webp|gif|bmp|svg|heic|heif)$/i.test(file.name);
        let filename = file.name;
        if (!filename || filename === 'image.png' || filename === 'blob') {
          const ext = file.type.split('/')[1]?.replace('jpeg', 'jpg') || (isImage ? 'png' : 'bin');
          filename = isImage
            ? `pasted-image-${Date.now()}-${idx + 1}.${ext}`
            : `attachment-${Date.now()}-${idx + 1}.${ext}`;
        }
        const previewUrl = isImage ? URL.createObjectURL(file) : null;
        return {
          localId: `pending-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
          file,
          filename,
          sizeBytes: file.size,
          isImage,
          previewUrl,
          status: 'uploading',
        };
      });

      setPendingAttachments((prev) => [...prev, ...added]);
      for (const item of added) {
        void uploadSinglePending(item.localId, item.file, item.filename);
      }
      window.setTimeout(() => {
        textareaRef.current?.focus();
      }, 0);
    },
    [uploadSinglePending]
  );

  const handleRemovePendingAttachment = useCallback((localId: string) => {
    setPendingAttachments((prev) => {
      const target = prev.find((item) => item.localId === localId);
      if (target?.previewUrl) {
        URL.revokeObjectURL(target.previewUrl);
      }
      return prev.filter((item) => item.localId !== localId);
    });
  }, []);

  const handleRetryPendingAttachment = useCallback(
    (localId: string) => {
      const target = pendingAttachmentsRef.current.find((item) => item.localId === localId);
      if (!target) return;
      setPendingAttachments((prev) =>
        prev.map((item) =>
          item.localId === localId
            ? { ...item, status: 'uploading', error: undefined }
            : item
        )
      );
      void uploadSinglePending(target.localId, target.file, target.filename);
    },
    [uploadSinglePending]
  );

  const handleFileInputChange = useCallback(
    (e: React.ChangeEvent<HTMLInputElement>) => {
      if (e.target.files && e.target.files.length > 0) {
        enqueueAttachmentFiles(e.target.files);
      }
      e.target.value = '';
    },
    [enqueueAttachmentFiles]
  );

  const handleTextareaPaste = useCallback(
    (e: React.ClipboardEvent<HTMLTextAreaElement>) => {
      const clipboard = e.clipboardData;
      if (!clipboard) return;
      const imageFiles: File[] = [];
      if (clipboard.items && clipboard.items.length > 0) {
        for (const item of Array.from(clipboard.items)) {
          if (item.kind === 'file' && item.type.startsWith('image/')) {
            const f = item.getAsFile();
            if (f) imageFiles.push(f);
          }
        }
      } else if (clipboard.files && clipboard.files.length > 0) {
        for (const f of Array.from(clipboard.files)) {
          if (f.type.startsWith('image/')) {
            imageFiles.push(f);
          }
        }
      }
      if (imageFiles.length === 0) return;

      const plainText = clipboard.getData('text/plain');
      if (!plainText) {
        e.preventDefault();
      }
      enqueueAttachmentFiles(imageFiles);
    },
    [enqueueAttachmentFiles]
  );

  const handleSend = useCallback(
    async (overrideText?: string) => {
      const content = (overrideText ?? inputText).trim();
      const currentAttachments = overrideText ? [] : pendingAttachmentsRef.current;
      const hasUploading = currentAttachments.some((item) => item.status === 'uploading');
      const readyAttachments = currentAttachments.filter(
        (item): item is PendingAttachment & { uploaded: MessageAttachment } =>
          item.status === 'ready' && Boolean(item.uploaded)
      );
      if (hasUploading) return;
      if (!content && readyAttachments.length === 0) return;

      const attachmentIds = readyAttachments.map((item) => item.uploaded.id);
      const attachmentKey = getAttachmentKey(attachmentIds);
      const optimisticAttachments: MessageAttachment[] = readyAttachments.map((item) => ({
        ...item.uploaded,
        url: item.previewUrl || item.uploaded.url,
      }));

      const currentFocusTopicId = focusTopicId;
      const currentQuotedMessage = overrideText ? null : quotedMessage;
      const currentPathOption = pathOption;
      const currentAgentType = selectedAgentType;
      const currentForceNewRun = overrideText ? false : forceNewRun;

      const effectiveTopicId =
        currentQuotedMessage?.topic_id ?? currentFocusTopicId ?? null;
      const effectiveTopic = effectiveTopicId
        ? topicsById[effectiveTopicId] ?? currentQuotedMessage?.topic ?? null
        : null;
      const quotedSnapshot: QuotedMessageSnapshot | undefined = currentQuotedMessage
        ? {
            id: currentQuotedMessage.id,
            role: currentQuotedMessage.role,
            content: currentQuotedMessage.content,
            topic_id: currentQuotedMessage.topic_id,
            topic_title:
              topicsById[currentQuotedMessage.topic_id]?.title ??
              currentQuotedMessage.topic?.title ??
              null,
            created_at: currentQuotedMessage.created_at,
          }
        : undefined;

      setPendingSendCount((count) => count + 1);
      setErrorBanner(null);
      if (!overrideText) {
        setInputText('');
        setPendingAttachments((prev) =>
          prev.filter((item) => item.status === 'error')
        );
        setQuotedMessage(null);
        setForceNewRun(false);
        if (textareaRef.current) {
          textareaRef.current.style.height = 'auto';
        }
      }

      const tempId = `temp-user-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
      const optimisticUser: Message = {
        id: tempId,
        topic_id: effectiveTopicId ?? '__routing__',
        role: 'user',
        content,
        created_at: new Date().toISOString(),
        metadata: {
          optimistic: true,
          routing: !effectiveTopicId,
          ...(optimisticAttachments.length > 0
            ? { attachments: optimisticAttachments }
            : {}),
          ...(quotedSnapshot
            ? {
                quoted_message_id: quotedSnapshot.id,
                quoted_message: quotedSnapshot,
              }
            : {}),
        },
        topic: effectiveTopic,
      };
      pendingOptimisticRef.current.push({
        tempId,
        content,
        attachmentKey,
        focusTopicId: effectiveTopicId,
      });
      setStreamsByKey((prev) => {
        const next: Record<string, StreamPageState> = { ...prev };
        const activeKey = currentFocusTopicId ?? ALL_STREAM_KEY;
        const activeStream = prev[activeKey] ?? { ...EMPTY_STREAM, loaded: true };
        next[activeKey] = {
          ...activeStream,
          messages: [...activeStream.messages, optimisticUser],
        };
        if (activeKey !== ALL_STREAM_KEY && prev[ALL_STREAM_KEY]?.loaded) {
          next[ALL_STREAM_KEY] = {
            ...prev[ALL_STREAM_KEY],
            messages: [...prev[ALL_STREAM_KEY].messages, optimisticUser],
          };
        }
        if (
          effectiveTopicId &&
          effectiveTopicId !== activeKey &&
          prev[effectiveTopicId]?.loaded
        ) {
          next[effectiveTopicId] = {
            ...prev[effectiveTopicId],
            messages: [...prev[effectiveTopicId].messages, optimisticUser],
          };
        }
        return next;
      });

      try {
        const res = await sendChat({
          content,
          attachment_ids: attachmentIds.length > 0 ? attachmentIds : undefined,
          focus_topic_id: currentFocusTopicId,
          quoted_message_id: currentQuotedMessage?.id ?? null,
          force_path: currentPathOption === 'auto' ? null : currentPathOption,
          force_new_run: currentForceNewRun || undefined,
          agent_type: currentAgentType === defaultAgentType ? null : currentAgentType,
        });

        for (const item of readyAttachments) {
          if (item.previewUrl) {
            URL.revokeObjectURL(item.previewUrl);
          }
        }

        if (res.topic) {
          setTopics((prev) => upsertTopic(prev, res.topic));
        }
        if (res.reassigned_messages && res.reassigned_messages.length > 0) {
          setStreamsByKey((prev) =>
            res.reassigned_messages!.reduce(
              (acc, msg) =>
                applyMessageUpdatedToStreams(acc, {
                  ...msg,
                  topic: res.topic ?? msg.topic,
                }),
              prev
            )
          );
        }
        if (res.user_message) {
          pendingOptimisticRef.current = pendingOptimisticRef.current.filter(
            (item) => item.tempId !== tempId
          );
          if (!effectiveTopicId) {
            markRecentlyRoutedMessage(
              res.user_message.id,
              res.topic?.id ?? res.user_message.topic_id
            );
          }
          const enrichedUser: Message = {
            ...res.user_message,
            topic: res.topic ?? res.user_message.topic,
            session_run:
              !res.steered_run_id &&
              res.session_run &&
              res.session_run.trigger_message_id === res.user_message.id
                ? res.session_run
                : res.user_message.session_run,
          };
          setStreamsByKey((prev) =>
            applyMessageCreatedToStreams(prev, enrichedUser, tempId)
          );
        }
        if (res.assistant_message) {
          const enrichedAssistant: Message = {
            ...res.assistant_message,
            topic: res.topic ?? res.assistant_message.topic,
          };
          setStreamsByKey((prev) =>
            applyMessageCreatedToStreams(prev, enrichedAssistant)
          );
          if (
            !isMessageStreaming(enrichedAssistant) &&
            Boolean(enrichedAssistant.content?.trim())
          ) {
            clearRecentlyRoutedForReply({
              replyToMessageId: res.user_message?.id ?? null,
              topicId: res.topic?.id ?? enrichedAssistant.topic_id,
            });
          }
        }
        if (res.session_run) {
          setRunsById((prev) => ({
            ...prev,
            [res.session_run!.id]: mergeRun(
              prev[res.session_run!.id],
              res.session_run!
            ),
          }));
        }
      } catch (err) {
        pendingOptimisticRef.current = pendingOptimisticRef.current.filter(
          (item) => item.tempId !== tempId
        );
        setStreamsByKey((prev) => {
          const next: Record<string, StreamPageState> = {};
          for (const [key, stream] of Object.entries(prev)) {
            next[key] = {
              ...stream,
              messages: stream.messages.filter((m) => m.id !== tempId),
            };
          }
          return next;
        });
        setErrorBanner(
          err instanceof Error ? err.message : '发送消息失败，请稍后重试'
        );
        if (!overrideText) {
          setInputText((prev) => (prev.trim() ? prev : content));
          if (readyAttachments.length > 0) {
            setPendingAttachments((prev) => [...readyAttachments, ...prev]);
          }
          if (currentQuotedMessage) {
            setQuotedMessage((prev) => prev ?? currentQuotedMessage);
          }
        }
      } finally {
        setPendingSendCount((count) => Math.max(0, count - 1));
      }
    },
    [
      inputText,
      focusTopicId,
      quotedMessage,
      pathOption,
      selectedAgentType,
      defaultAgentType,
      forceNewRun,
      topicsById,
      markRecentlyRoutedMessage,
      clearRecentlyRoutedForReply,
    ]
  );

  const handleReassignMessage = useCallback(
    async (messageId: string, payload: ReassignTopicPayload) => {
      try {
        const res = await reassignMessageTopic(messageId, payload);
        if (res.topic) {
          setTopics((prev) => upsertTopic(prev, res.topic));
        }
        if (res.message) {
          setStreamsByKey((prev) =>
            applyMessageUpdatedToStreams(prev, {
              ...res.message,
              topic: res.topic ?? res.message.topic,
            })
          );
        }
        // Refresh topics to keep counts accurate
        fetchTopics()
          .then((list) => setTopics(list))
          .catch(() => { });
      } catch (err) {
        setErrorBanner(
          err instanceof Error ? err.message : '调整话题归属失败'
        );
      }
    },
    []
  );

  const exitSelectionMode = useCallback(() => {
    setSelectionMode(false);
    setSelectedMessageIds(new Set());
    setBatchMoveOpen(false);
    setBatchSplitOpen(false);
    setBatchSplitTitle('');
    lastSelectedMsgIdRef.current = null;
  }, []);

  useEffect(() => {
    if ((!selectionMode && !quotedMessage) || artifactPreview) return;
    const handleEsc = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        if (selectionMode) {
          exitSelectionMode();
        } else if (quotedMessage) {
          setQuotedMessage(null);
        }
      }
    };
    window.addEventListener('keydown', handleEsc);
    return () => window.removeEventListener('keydown', handleEsc);
  }, [selectionMode, quotedMessage, artifactPreview, exitSelectionMode]);

  const handlePreviewArtifact = useCallback(
    (items: ArtifactPreviewItem[], initialIndex: number) => {
      if (items.length === 0) return;
      const safeIndex = Math.max(0, Math.min(items.length - 1, initialIndex));
      setArtifactPreview({ items, index: safeIndex });
    },
    []
  );

  const handleQuoteMessage = useCallback((message: Message) => {
    setQuotedMessage(message);
    window.setTimeout(() => {
      textareaRef.current?.focus();
    }, 0);
  }, []);

  const handleStartMultiSelect = useCallback((messageId: string) => {
    setQuotedMessage(null);
    setSelectionMode(true);
    setSelectedMessageIds(new Set([messageId]));
    setBatchMoveOpen(false);
    setBatchSplitOpen(false);
    lastSelectedMsgIdRef.current = messageId;
  }, []);

  const handleToggleSelectMessage = useCallback(
    (messageId: string, shiftKey = false) => {
      setSelectedMessageIds((prev) => {
        const next = new Set(prev);
        if (shiftKey && lastSelectedMsgIdRef.current) {
          const selectable = visibleMessages.filter(
            (m) => m.role !== 'system' && !m.metadata?.optimistic
          );
          const startIdx = selectable.findIndex(
            (m) => m.id === lastSelectedMsgIdRef.current
          );
          const endIdx = selectable.findIndex((m) => m.id === messageId);
          if (startIdx >= 0 && endIdx >= 0) {
            const [lo, hi] = startIdx < endIdx ? [startIdx, endIdx] : [endIdx, startIdx];
            for (let i = lo; i <= hi; i += 1) {
              next.add(selectable[i].id);
            }
            return next;
          }
        }
        if (next.has(messageId)) {
          next.delete(messageId);
        } else {
          next.add(messageId);
        }
        return next;
      });
      lastSelectedMsgIdRef.current = messageId;
    },
    [visibleMessages]
  );

  const handleBatchReassign = useCallback(
    async (payload: Omit<BatchReassignTopicPayload, 'message_ids'>) => {
      const ids = Array.from(selectedMessageIds);
      if (ids.length === 0 || batchBusy) return;
      setBatchBusy(true);
      try {
        const res = await batchReassignMessageTopics({
          ...payload,
          message_ids: ids,
        });
        if (res.topic) {
          setTopics((prev) => upsertTopic(prev, res.topic));
        }
        if (res.messages?.length) {
          setStreamsByKey((prev) =>
            res.messages.reduce(
              (acc, msg) =>
                applyMessageUpdatedToStreams(acc, {
                  ...msg,
                  topic: res.topic ?? msg.topic,
                }),
              prev
            )
          );
        }
        fetchTopics()
          .then((list) => setTopics(list))
          .catch(() => { });
        exitSelectionMode();
      } catch (err) {
        setErrorBanner(
          err instanceof Error ? err.message : '批量调整话题归属失败'
        );
      } finally {
        setBatchBusy(false);
      }
    },
    [selectedMessageIds, batchBusy, exitSelectionMode]
  );

  const handleOpenLogDrawer = useCallback(async (runId: string) => {
    setActiveDrawerRunId(runId);
    try {
      const fullRun = await fetchRun(runId);
      setRunsById((prev) => ({
        ...prev,
        [fullRun.id]: mergeRun(prev[fullRun.id], fullRun),
      }));
      if (fullRun.raw_logs && fullRun.raw_logs.length > 0) {
        setRawLogsByRunId((prev) => ({
          ...prev,
          [fullRun.id]:
            (prev[fullRun.id]?.length ?? 0) >= fullRun.raw_logs!.length
              ? prev[fullRun.id]
              : fullRun.raw_logs!,
        }));
      }
    } catch {
      // Keep live SSE logs if fetchRun fails
    }
  }, []);

  const handleResumeRun = useCallback(
    async (runId: string, payload: ResumeRunPayload) => {
      try {
        const updated = await resumeRun(runId, payload);
        setRunsById((prev) => ({
          ...prev,
          [updated.id]: mergeRun(prev[updated.id], updated),
        }));
      } catch (err) {
        setErrorBanner(
          err instanceof Error ? err.message : '恢复任务失败，请重试'
        );
      }
    },
    []
  );

  const handleCancelRun = useCallback(async (runId: string) => {
    try {
      const updated = await cancelRun(runId);
      setRunsById((prev) => ({
        ...prev,
        [updated.id]: mergeRun(prev[updated.id], updated),
      }));
    } catch (err) {
      setErrorBanner(err instanceof Error ? err.message : '取消任务失败');
    }
  }, []);

  const handleRetryRun = useCallback(async (runId: string) => {
    try {
      const newRun = await retryRun(runId);
      setRunsById((prev) => ({
        ...prev,
        [newRun.id]: mergeRun(prev[newRun.id], newRun),
      }));
      if (newRun.trigger_message_id) {
        setStreamsByKey((prev) => {
          let changed = false;
          const next: Record<string, StreamPageState> = { ...prev };
          for (const [key, stream] of Object.entries(prev)) {
            if (
              stream.messages.some(
                (m) =>
                  m.id === newRun.trigger_message_id &&
                  m.session_run?.id !== newRun.id
              )
            ) {
              next[key] = {
                ...stream,
                messages: stream.messages.map((m) =>
                  m.id === newRun.trigger_message_id
                    ? {
                        ...m,
                        metadata: {
                          ...(m.metadata ?? {}),
                          session_run_id: newRun.id,
                        },
                        session_run: newRun,
                      }
                    : m
                ),
              };
              changed = true;
            }
          }
          return changed ? next : prev;
        });
      }
    } catch (err) {
      setErrorBanner(err instanceof Error ? err.message : '重试任务失败');
    }
  }, []);

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      handleSend();
    }
  };

  const handleTextareaChange = (e: React.ChangeEvent<HTMLTextAreaElement>) => {
    setInputText(e.target.value);
    const el = e.target;
    el.style.height = 'auto';
    el.style.height = `${Math.min(el.scrollHeight, 160)}px`;
  };

  const temporarilyVisibleTopicMessageIds = useMemo(
    () => new Set(Object.keys(recentlyRoutedMessageIds)),
    [recentlyRoutedMessageIds]
  );

  const activeDrawerRun = activeDrawerRunId
    ? runsById[activeDrawerRunId] ?? null
    : null;

  return (
    <div className="h-screen w-screen overflow-hidden flex bg-[#FAF8F5] text-[#262422]">
      {/* Desktop Sidebar */}
      <div className="hidden md:flex h-full">
        <Sidebar
          topics={topics}
          focusTopicId={focusTopicId}
          globalKikiStatus={globalKikiStatus}
          companionPose={companionPose}
          companionCaption={companionCaption}
          sseConnected={sseConnected}
          onSelectAllStream={handleSelectAllStream}
          onSelectTopic={handleSelectTopic}
          onCreateTopic={handleCreateTopic}
          onRenameTopic={handleRenameTopic}
          onArchiveTopic={handleArchiveTopic}
          onOpenTopicSettings={(topic) => {
            setWorkspaceTargetTopic(topic);
            setWorkspaceModalOpen(true);
          }}
          onOpenMemoryModal={() => setMemoryModalOpen(true)}
          onOpenSchedulesModal={() => setSchedulesModalOpen(true)}
          onReassignMessage={handleReassignMessage}
          authUsername={authUsername}
          onLogout={onLogout}
        />
      </div>

      {/* Mobile Sidebar Drawer */}
      {mobileSidebarOpen && (
        <div className="fixed inset-0 z-40 flex md:hidden">
          <div
            onClick={() => setMobileSidebarOpen(false)}
            className="fixed inset-0 bg-black/25 backdrop-blur-[1px]"
          />
          <div className="relative z-10 h-full">
            <Sidebar
              topics={topics}
              focusTopicId={focusTopicId}
              globalKikiStatus={globalKikiStatus}
              companionPose={companionPose}
              companionCaption={companionCaption}
              sseConnected={sseConnected}
              onSelectAllStream={handleSelectAllStream}
              onSelectTopic={handleSelectTopic}
              onCreateTopic={handleCreateTopic}
              onRenameTopic={handleRenameTopic}
              onArchiveTopic={handleArchiveTopic}
              onOpenTopicSettings={(topic) => {
                setMobileSidebarOpen(false);
                setWorkspaceTargetTopic(topic);
                setWorkspaceModalOpen(true);
              }}
              onOpenMemoryModal={() => {
                setMobileSidebarOpen(false);
                setMemoryModalOpen(true);
              }}
              onOpenSchedulesModal={() => {
                setMobileSidebarOpen(false);
                setSchedulesModalOpen(true);
              }}
              onReassignMessage={handleReassignMessage}
              authUsername={authUsername}
              onLogout={onLogout}
            />
          </div>
        </div>
      )}

      {/* Main Workspace */}
      <main className="flex-1 min-w-0 h-full flex flex-col kiki-paper-bg">
        {/* Dual-mode Top Header */}
        <header className="h-14 shrink-0 px-4 sm:px-6 bg-[#FAF8F5]/90 backdrop-blur-md border-b border-[#E8E2D9] flex items-center justify-between gap-3">
          <div className="flex items-center gap-2.5 min-w-0">
            <button
              type="button"
              onClick={() => setMobileSidebarOpen(true)}
              aria-label="打开侧边栏"
              className="md:hidden p-1.5 rounded-lg text-[#5A534C] hover:bg-[#EFEAE2]"
            >
              <Menu className="w-5 h-5" />
            </button>

            {focusTopicId && focusedTopic ? (
              <div className="flex items-center gap-2.5 min-w-0">
                <button
                  type="button"
                  onClick={handleSelectAllStream}
                  className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg text-xs font-medium text-[#5A534C] bg-white hover:bg-[#F3EFE9] border border-[#E5DED4] transition-colors shrink-0"
                >
                  <ArrowLeft className="w-3.5 h-3.5" />
                  <span>返回全局流</span>
                </button>
                <div className="min-w-0 flex items-center gap-2">
                  <span className="text-sm font-semibold text-[#262422] truncate">
                    Topic Focus · <span className="text-[#5B7A95]">#{focusedTopic.title}</span>
                  </span>
                  <span className="hidden sm:inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-medium bg-[#EAF0F5] text-[#44637D] border border-[#CFE0EC] shrink-0">
                    <Lock className="w-3 h-3" />
                    锁定当前话题（绕过路由）
                  </span>
                </div>
              </div>
            ) : (
              <div className="flex items-center gap-2 min-w-0">
                <span className="text-sm font-semibold text-[#262422] truncate">
                  All Stream · 全局流
                </span>
                <span className="hidden sm:inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] text-[#7D756C] bg-white border border-[#E8E2D9]">
                  <Sparkles className="w-3 h-3 text-[#5B7A95]" />
                  自动分流归类
                </span>
              </div>
            )}
          </div>

          <div className="flex items-center gap-2 shrink-0">
            <button
              type="button"
              role="switch"
              aria-checked={showAllTopicTags}
              onClick={() =>
                setShowAllTopicTags((prev) => {
                  const next = !prev;
                  try {
                    localStorage.setItem('kiki_show_all_topic_tags', String(next));
                  } catch {
                    // ignore storage errors
                  }
                  return next;
                })
              }
              title={
                showAllTopicTags
                  ? '关闭后日常隐藏话题与引擎标签，鼠标悬停消息时显示'
                  : '开启后始终显示每条消息的话题与执行引擎标签'
              }
              className={`inline-flex items-center gap-2 px-2.5 py-1 rounded-lg text-xs font-medium border transition-colors ${
                showAllTopicTags
                  ? 'bg-[#EAF0F5] text-[#3B5972] border-[#CFE0EC]'
                  : 'bg-white hover:bg-[#F3EFE9] text-[#5A534C] border-[#E5DED4]'
              }`}
            >
              <span className="hidden sm:inline">显示全部标签</span>
              <span
                className={`relative inline-flex h-4 w-7 shrink-0 items-center rounded-full transition-colors ${
                  showAllTopicTags ? 'bg-[#5B7A95]' : 'bg-[#D6CFC5]'
                }`}
              >
                <span
                  className={`inline-block h-3 w-3 transform rounded-full bg-white shadow-sm transition-transform ${
                    showAllTopicTags ? 'translate-x-3.5' : 'translate-x-0.5'
                  }`}
                />
              </span>
            </button>
            <button
              type="button"
              onClick={() => {
                setDesktopContext(null);
                setDesktopModalOpen(true);
              }}
              title="接管 Kiki 服务器桌面（实时画面与远程操控）"
              className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg text-xs font-medium text-[#5A534C] bg-white hover:bg-[#F3EFE9] border border-[#E5DED4] transition-colors"
            >
              <Monitor className="w-3.5 h-3.5 text-[#D97706]" />
              <span className="hidden sm:inline">桌面接管</span>
              {desktopSessionActive && (
                <span className="w-1.5 h-1.5 rounded-full bg-emerald-500 animate-pulse" />
              )}
            </button>
            <button
              type="button"
              onClick={() => {
                setWorkspaceTargetTopic(focusedTopic);
                setWorkspaceModalOpen(true);
              }}
              title={
                focusedTopic
                  ? `管理话题 #${focusedTopic.title} 与全局工作空间目录`
                  : '管理 Kiki 工作空间与主信息流目录'
              }
              className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg text-xs font-medium text-[#5A534C] bg-white hover:bg-[#F3EFE9] border border-[#E5DED4] transition-colors"
            >
              <FolderOpen className="w-3.5 h-3.5 text-[#5B7A95]" />
              <span className="hidden sm:inline">
                {focusedTopic ? '话题目录' : '工作空间'}
              </span>
            </button>
          </div>
        </header>

        {/* Error Banner */}
        {errorBanner && (
          <div className="px-4 sm:px-6 py-2 bg-rose-50 border-b border-rose-200 text-xs text-rose-800 flex items-center justify-between gap-3">
            <span className="truncate">{errorBanner}</span>
            <button
              type="button"
              onClick={() => setErrorBanner(null)}
              className="p-0.5 rounded hover:bg-rose-100 text-rose-600"
            >
              <X className="w-3.5 h-3.5" />
            </button>
          </div>
        )}

        {/* Message List */}
        <UnifiedMessageList
          messages={visibleMessages}
          topicsById={topicsById}
          allTopics={topics}
          adapters={adapters}
          runsById={runsById}
          focusTopicId={focusTopicId}
          showAllTopicTags={showAllTopicTags}
          temporarilyVisibleTopicMessageIds={temporarilyVisibleTopicMessageIds}
          hasMore={currentStream.hasMore}
          loadingInitial={currentStream.loadingInitial}
          loadingOlder={currentStream.loadingOlder}
          onLoadOlder={handleLoadOlder}
          sending={hasPendingSends}
          pendingSendCount={pendingSendCount}
          selectionMode={selectionMode}
          selectedMessageIds={selectedMessageIds}
          onToggleSelectMessage={handleToggleSelectMessage}
          onStartMultiSelect={handleStartMultiSelect}
          onQuoteMessage={handleQuoteMessage}
          onSelectTopic={handleSelectTopic}
          onReassignMessage={handleReassignMessage}
          onOpenLogDrawer={handleOpenLogDrawer}
          onResumeRun={handleResumeRun}
          onCancelRun={handleCancelRun}
          onRetryRun={handleRetryRun}
          onPreviewArtifact={handlePreviewArtifact}
          onOpenDesktopTakeover={(ctx) => {
            setDesktopContext(ctx);
            setDesktopModalOpen(true);
          }}
          onStarterPrompt={(prompt) => handleSend(prompt)}
        />

        {/* Bottom Composer or Hidden Multi-Select Floating Bar */}
        <div className="shrink-0 px-4 sm:px-6 lg:px-8 pb-4 pt-2 bg-gradient-to-t from-[#FAF8F5] via-[#FAF8F5] to-transparent">
          <div className="max-w-3xl mx-auto">
            {selectionMode ? (
              <div className="relative rounded-2xl bg-white border border-[#D8CFC2] shadow-lg shadow-stone-900/5 px-4 py-3 flex flex-wrap items-center justify-between gap-3 animate-kiki-fade-up">
                <div className="flex items-center gap-2.5 text-xs text-[#4E4842]">
                  <span className="inline-flex items-center justify-center px-2 py-0.5 rounded-full bg-[#EAF0F5] text-[#3B5972] font-semibold">
                    已选 {selectedMessageIds.size} 条
                  </span>
                  <span className="hidden sm:inline text-[#8C8378]">
                    点击气泡多选 · Shift 区间连选
                  </span>
                </div>

                {batchSplitOpen ? (
                  <form
                    onSubmit={(e) => {
                      e.preventDefault();
                      void handleBatchReassign({
                        action: 'split',
                        new_topic_title: batchSplitTitle.trim() || undefined,
                      });
                    }}
                    className="flex items-center gap-2 flex-1 justify-end min-w-[240px]"
                  >
                    <input
                      type="text"
                      autoFocus
                      value={batchSplitTitle}
                      onChange={(e) => setBatchSplitTitle(e.target.value)}
                      placeholder="新话题标题（留空自动命名）"
                      className="w-48 sm:w-56 px-2.5 py-1.5 text-xs rounded-lg border border-[#E8E2D9] bg-[#FAF8F5] focus:outline-none focus:border-[#5B7A95]"
                    />
                    <button
                      type="button"
                      onClick={() => {
                        setBatchSplitOpen(false);
                        setBatchSplitTitle('');
                      }}
                      className="px-2 py-1.5 text-xs text-[#7A7269] hover:text-[#262422]"
                    >
                      返回
                    </button>
                    <button
                      type="submit"
                      disabled={batchBusy || selectedMessageIds.size === 0}
                      className="inline-flex items-center gap-1 px-3 py-1.5 rounded-lg text-xs font-medium bg-[#5B7A95] text-white hover:bg-[#4A6882] disabled:opacity-40"
                    >
                      <Check className="w-3.5 h-3.5" />
                      确认拆分
                    </button>
                  </form>
                ) : (
                  <div className="flex items-center gap-2 flex-wrap">
                    <div className="relative">
                      <button
                        type="button"
                        disabled={batchBusy || selectedMessageIds.size === 0}
                        onClick={() => setBatchMoveOpen((prev) => !prev)}
                        className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl text-xs font-medium bg-[#FAF8F5] hover:bg-[#F1ECE5] border border-[#E4DDD2] text-[#262422] disabled:opacity-40 transition-colors"
                      >
                        <FolderInput className="w-3.5 h-3.5 text-[#5B7A95]" />
                        <span>移至话题</span>
                      </button>

                      {batchMoveOpen && (
                        <div className="absolute bottom-full right-0 mb-2 w-56 rounded-xl bg-white border border-[#E8E2D9] shadow-xl shadow-stone-900/10 p-1.5 z-50">
                          <div className="px-2.5 py-1 text-[10px] font-medium uppercase tracking-wider text-[#8C8378]">
                            选择目标话题
                          </div>
                          <div className="max-h-48 overflow-y-auto space-y-0.5">
                            {topics
                              .filter((t) => t.status === 'active')
                              .map((t) => (
                                <button
                                  key={t.id}
                                  type="button"
                                  disabled={batchBusy}
                                  onClick={() => {
                                    setBatchMoveOpen(false);
                                    void handleBatchReassign({
                                      action: 'move',
                                      target_topic_id: t.id,
                                    });
                                  }}
                                  className="w-full text-left px-2.5 py-1.5 rounded-lg text-xs text-[#3A3530] hover:bg-[#FAF8F5] truncate transition-colors"
                                >
                                  #{t.title}
                                </button>
                              ))}
                          </div>
                        </div>
                      )}
                    </div>

                    <button
                      type="button"
                      disabled={batchBusy || selectedMessageIds.size === 0}
                      onClick={() => {
                        setBatchMoveOpen(false);
                        setBatchSplitOpen(true);
                      }}
                      className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl text-xs font-medium bg-[#5B7A95] hover:bg-[#4B6882] text-white disabled:opacity-40 transition-colors"
                    >
                      <GitBranchPlus className="w-3.5 h-3.5" />
                      <span>拆为新话题</span>
                    </button>

                    <button
                      type="button"
                      onClick={exitSelectionMode}
                      className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-xl text-xs text-[#7A7269] hover:text-[#262422] hover:bg-[#F3EFE9] transition-colors"
                    >
                      <X className="w-3.5 h-3.5" />
                      <span>取消</span>
                    </button>
                  </div>
                )}
              </div>
            ) : (
              <>
            {/* Subtle Path Toggle Row */}
            <div className="flex items-center justify-between gap-2 mb-1.5 px-1 flex-wrap">
              <div className="flex items-center gap-1.5 flex-wrap">
                {adapters.length > 0 && (
                  <>
                    <select
                      aria-label="选择重型任务执行器"
                      value={selectedAgentType}
                      onChange={(e) => {
                        setSelectedAgentType(e.target.value);
                        setDefaultAgentSavedFlash(false);
                      }}
                      title={
                        selectedAgentType === 'auto'
                          ? '由 Kiki 自动识别并选择最合适的执行引擎'
                          : adapters.find((a) => a.id === selectedAgentType)?.install_hint ??
                            '选择重型任务 Adapter'
                      }
                      className="h-7 px-2 rounded-xl text-[11px] font-medium bg-white text-[#4E4740] border border-[#E5DED4] focus:outline-none focus:border-[#5B7A95] cursor-pointer"
                    >
                      <option value="auto">
                        ✦ 自动选择引擎{defaultAgentType === 'auto' ? '（默认）' : ''}
                      </option>
                      {adapters.map((adapter) => (
                        <option key={adapter.id} value={adapter.id}>
                          {adapter.available ? '● ' : '○ '}
                          {adapter.name}
                          {defaultAgentType === adapter.id ? '（默认）' : ''}
                        </option>
                      ))}
                    </select>

                    {selectedAgentType !== defaultAgentType ? (
                      <>
                        <button
                          type="button"
                          disabled={savingDefaultAgent}
                          onClick={() => void handleSaveDefaultAgent(selectedAgentType)}
                          title="将当前选中的引擎保存为持久化默认引擎"
                          className="h-7 inline-flex items-center gap-1 px-2 rounded-xl text-[11px] font-medium bg-[#EAF0F5] hover:bg-[#DCE7F0] text-[#3B5972] border border-[#CFE0EC] transition-colors disabled:opacity-50"
                        >
                          <Pin className="w-3 h-3" />
                          <span>{savingDefaultAgent ? '保存中…' : '设为默认'}</span>
                        </button>
                        <button
                          type="button"
                          onClick={() => setSelectedAgentType(defaultAgentType)}
                          title={`当前为临时单次切换；点击恢复默认（${
                            defaultAgentType === 'auto'
                              ? '自动选择引擎'
                              : adapters.find((a) => a.id === defaultAgentType)?.name ??
                                defaultAgentType
                          }）`}
                          className="h-7 inline-flex items-center gap-1 px-1.5 rounded-xl text-[11px] text-[#7A7269] hover:text-[#262422] hover:bg-[#EFEAE2] transition-colors"
                        >
                          <RotateCcw className="w-3 h-3" />
                          <span className="hidden sm:inline">恢复默认</span>
                        </button>
                      </>
                    ) : defaultAgentSavedFlash ? (
                      <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-medium bg-emerald-50 text-emerald-700 border border-emerald-200">
                        <Check className="w-3 h-3" />
                        <span>已设为默认</span>
                      </span>
                    ) : defaultAgentType !== 'auto' ? (
                      <span
                        title="当前引擎为已保存的持久化默认引擎；你仍可在对话中口头指定其他引擎，或在下拉框临时切换"
                        className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] text-[#6F6860] bg-[#F3EFE9] border border-[#E5DED4]"
                      >
                        <Pin className="w-2.5 h-2.5 text-[#5B7A95]" />
                        <span>默认</span>
                      </span>
                    ) : null}
                  </>
                )}
              </div>

              <div className="flex items-center gap-2">
                {activeRunCount > 0 && (
                  <span className="inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full text-[11px] font-medium bg-[#EAF0F5] text-[#44637D] border border-[#CFE0EC]">
                    <span className="w-1.5 h-1.5 rounded-full bg-[#5B7A95] animate-pulse" />
                    <span>{activeRunCount} 个任务并行中 · 可随时继续输入</span>
                  </span>
                )}
                <span className="text-[11px] text-[#9A9187] hidden sm:inline">
                  Enter 发送 · Shift + Enter 换行 · 支持粘贴图片/附件
                </span>
              </div>
            </div>

            {/* Input Container */}
            <div
              onDragOver={(e) => {
                if (e.dataTransfer?.types?.includes('Files')) {
                  e.preventDefault();
                  e.dataTransfer.dropEffect = 'copy';
                  setIsDraggingFiles(true);
                }
              }}
              onDragLeave={(e) => {
                if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
                  setIsDraggingFiles(false);
                }
              }}
              onDrop={(e) => {
                if (e.dataTransfer?.files && e.dataTransfer.files.length > 0) {
                  e.preventDefault();
                  setIsDraggingFiles(false);
                  enqueueAttachmentFiles(e.dataTransfer.files);
                } else {
                  setIsDraggingFiles(false);
                }
              }}
              className={`rounded-2xl bg-white border shadow-sm transition-all overflow-hidden ${
                isDraggingFiles
                  ? 'border-[#5B7A95] ring-2 ring-[#5B7A95]/25 bg-[#F7FAFC]'
                  : 'border-[#E4DDD2] focus-within:border-[#5B7A95] focus-within:ring-2 focus-within:ring-[#5B7A95]/15'
              }`}
            >
              {activeRunInContext && (() => {
                const runTopic = topicsById[activeRunInContext.topic_id];
                const runTitle = runTopic?.title ?? '当前任务';
                return (
                  <div
                    className={`px-3.5 py-1.5 border-b flex items-center justify-between gap-2 text-[11px] ${
                      forceNewRun
                        ? 'bg-[#F8F5F0] border-[#EAE3D9] text-[#6F6860]'
                        : 'bg-[#F0F5F9] border-[#DAE6F0] text-[#3B5972]'
                    }`}
                  >
                    <div className="flex items-center gap-1.5 min-w-0">
                      <span
                        className={`w-1.5 h-1.5 rounded-full shrink-0 ${
                          forceNewRun ? 'bg-[#9A9187]' : 'bg-[#5B7A95] animate-pulse'
                        }`}
                      />
                      <span className="truncate">
                        {forceNewRun
                          ? '已切换为独立新任务模式 · 本次发送不会并入进行中的任务'
                          : `「#${runTitle}」执行中 · 补充说明将自动并入当前任务`}
                      </span>
                    </div>
                    <button
                      type="button"
                      onClick={() => setForceNewRun((prev) => !prev)}
                      className="shrink-0 px-2 py-0.5 rounded-md font-medium bg-white/80 hover:bg-white border border-[#D4E0EA] text-[#3B5972] transition-colors"
                    >
                      {forceNewRun ? '恢复自动补充' : '作为独立新任务'}
                    </button>
                  </div>
                );
              })()}
              {quotedMessage && (() => {
                const quotedTopic =
                  topicsById[quotedMessage.topic_id] ?? quotedMessage.topic ?? null;
                const quotedSender =
                  quotedMessage.role === 'user'
                    ? '我的消息'
                    : quotedMessage.role === 'assistant'
                      ? 'Kiki'
                      : '系统消息';
                const quotedPreview =
                  quotedMessage.content.replace(/\s+/g, ' ').trim() || '（空消息）';
                return (
                  <div className="px-3.5 pt-2.5 pb-2 bg-[#F8F5F0] border-b border-[#EAE3D9] flex items-start justify-between gap-2.5">
                    <div className="min-w-0 flex-1 pl-2.5 border-l-2 border-[#5B7A95]">
                      <div className="flex items-center gap-1.5 flex-wrap text-[11px]">
                        <CornerUpLeft className="w-3 h-3 text-[#5B7A95] shrink-0" />
                        <span className="font-semibold text-[#3B5972]">
                          引用 {quotedSender}
                        </span>
                        {quotedTopic && (
                          <span className="inline-flex items-center px-1.5 py-0.5 rounded-full text-[10px] font-medium bg-[#EAF0F5] text-[#3B5972] border border-[#CFE0EC] max-w-[180px] truncate">
                            #{quotedTopic.title}
                          </span>
                        )}
                        <span className="text-[10px] text-[#8C8378] hidden sm:inline">
                          发送后自动归属此话题
                        </span>
                      </div>
                      <p className="mt-0.5 text-xs text-[#655E56] line-clamp-2 break-words">
                        {quotedPreview}
                      </p>
                    </div>
                    <button
                      type="button"
                      onClick={() => setQuotedMessage(null)}
                      aria-label="取消引用"
                      title="取消引用 (Esc)"
                      className="p-1 rounded-lg text-[#8C8378] hover:text-[#262422] hover:bg-[#EDE7DE] transition-colors shrink-0"
                    >
                      <X className="w-3.5 h-3.5" />
                    </button>
                  </div>
                );
              })()}
              {pendingAttachments.length > 0 && (
                <div className="px-3.5 pt-2.5 pb-1.5 bg-[#FAF8F5] border-b border-[#EAE3D9] flex items-center gap-2 flex-wrap">
                  {pendingAttachments.map((att) => {
                    const isCode = /\.(py|ts|tsx|js|jsx|json|ya?ml|toml|sql|sh|html|css)$/i.test(
                      att.filename
                    );
                    const isText = /\.(md|txt|csv|log|pdf|docx?|xlsx?|pptx?)$/i.test(
                      att.filename
                    );
                    const FileBadgeIcon = isCode
                      ? FileCode2
                      : isText
                        ? FileText
                        : FileIcon;
                    const sizeLabel = formatUploadSize(att.sizeBytes);
                    return att.isImage && att.previewUrl ? (
                      <div
                        key={att.localId}
                        className="group/att relative w-16 h-16 rounded-xl overflow-hidden border border-[#DED5C8] bg-white shrink-0"
                        title={att.error || att.filename}
                      >
                        <img
                          src={att.previewUrl}
                          alt={att.filename}
                          className="w-full h-full object-cover"
                        />
                        {att.status === 'uploading' && (
                          <div className="absolute inset-0 bg-black/45 flex items-center justify-center">
                            <Loader2 className="w-4 h-4 text-white animate-spin" />
                          </div>
                        )}
                        {att.status === 'error' && (
                          <button
                            type="button"
                            onClick={() => handleRetryPendingAttachment(att.localId)}
                            title={att.error || '上传失败，点击重试'}
                            className="absolute inset-0 bg-rose-900/75 text-white text-[10px] font-medium flex flex-col items-center justify-center gap-0.5 px-1"
                          >
                            <RotateCcw className="w-3.5 h-3.5" />
                            <span>重试</span>
                          </button>
                        )}
                        <button
                          type="button"
                          onClick={() => handleRemovePendingAttachment(att.localId)}
                          aria-label={`移除 ${att.filename}`}
                          className="absolute top-1 right-1 w-4 h-4 rounded-full bg-[#262422]/80 hover:bg-[#262422] text-white flex items-center justify-center opacity-85 group-hover/att:opacity-100 transition-opacity"
                        >
                          <X className="w-2.5 h-2.5" />
                        </button>
                      </div>
                    ) : (
                      <div
                        key={att.localId}
                        title={att.error || att.filename}
                        className={`inline-flex items-center gap-2 px-2.5 py-1.5 rounded-xl border text-xs max-w-[220px] ${
                          att.status === 'error'
                            ? 'bg-rose-50 border-rose-200 text-rose-700'
                            : 'bg-white border-[#DED5C8] text-[#3A3530]'
                        }`}
                      >
                        {att.status === 'uploading' ? (
                          <Loader2 className="w-3.5 h-3.5 text-[#5B7A95] animate-spin shrink-0" />
                        ) : (
                          <FileBadgeIcon className="w-3.5 h-3.5 text-[#5B7A95] shrink-0" />
                        )}
                        <div className="min-w-0">
                          <div className="truncate font-medium leading-tight">
                            {att.filename}
                          </div>
                          <div className="text-[10px] text-[#8C8378] leading-tight">
                            {att.status === 'error' ? '上传失败' : sizeLabel || '文件'}
                          </div>
                        </div>
                        {att.status === 'error' && (
                          <button
                            type="button"
                            onClick={() => handleRetryPendingAttachment(att.localId)}
                            title="重新上传"
                            className="p-0.5 rounded hover:bg-rose-100 shrink-0"
                          >
                            <RotateCcw className="w-3 h-3" />
                          </button>
                        )}
                        <button
                          type="button"
                          onClick={() => handleRemovePendingAttachment(att.localId)}
                          aria-label={`移除 ${att.filename}`}
                          className="p-0.5 rounded-full text-[#8C8378] hover:text-[#262422] hover:bg-[#EFEAE2] shrink-0"
                        >
                          <X className="w-3 h-3" />
                        </button>
                      </div>
                    );
                  })}
                </div>
              )}
              <div
                onClick={(e) => {
                  const target = e.target as HTMLElement;
                  if (!target.closest('button, a, input, select')) {
                    textareaRef.current?.focus();
                  }
                }}
                className="flex items-end gap-2 px-3 py-2 cursor-text"
              >
                <input
                  ref={fileInputRef}
                  type="file"
                  multiple
                  className="hidden"
                  onChange={handleFileInputChange}
                />
                <button
                  type="button"
                  onClick={() => fileInputRef.current?.click()}
                  title="上传附件或图片（支持直接粘贴截图 / 拖拽文件）"
                  aria-label="上传附件"
                  className="w-9 h-9 rounded-xl text-[#6F6860] hover:text-[#262422] hover:bg-[#F3EFE9] flex items-center justify-center shrink-0 transition-colors"
                >
                  <Paperclip className="w-4 h-4" />
                </button>
                <textarea
                  id="kiki-chat-input"
                  name="message"
                  ref={textareaRef}
                  rows={1}
                  value={inputText}
                  onChange={handleTextareaChange}
                  onKeyDown={handleKeyDown}
                  onPaste={handleTextareaPaste}
                  placeholder={
                    quotedMessage
                      ? `回复引用消息（自动归属至 #${(topicsById[quotedMessage.topic_id] ?? quotedMessage.topic)?.title ?? '原话题'}）...`
                      : activeRunInContext && !forceNewRun
                        ? '任务执行中，输入补充说明将自动并入当前任务...'
                        : focusedTopic
                          ? `在 #${focusedTopic.title} 中继续对话...`
                          : activeRunCount > 0
                            ? '后台任务执行中，可随时补充说明或开启新话题...'
                            : '和 Kiki 聊点什么，或直接交办一个后台任务...'
                  }
                  className="flex-1 resize-none bg-transparent text-sm text-[#262422] placeholder:text-[#A39A90] focus:outline-none min-h-[36px] max-h-40 leading-relaxed py-1.5"
                />

                <button
                  type="button"
                  disabled={
                    pendingAttachments.some((item) => item.status === 'uploading') ||
                    (!inputText.trim() &&
                      !pendingAttachments.some((item) => item.status === 'ready'))
                  }
                  onClick={() => handleSend()}
                  aria-label="发送消息"
                  className="w-9 h-9 rounded-xl bg-[#5B7A95] hover:bg-[#4B6882] text-white flex items-center justify-center shrink-0 transition-all active:scale-95 disabled:opacity-40 disabled:hover:bg-[#5B7A95]"
                >
                  <Send className="w-4 h-4" />
                </button>
              </div>
            </div>
              </>
            )}
          </div>
        </div>
      </main>

      {/* Workspace & Directory Mounts Modal */}
      <WorkspaceModal
        open={workspaceModalOpen}
        focusTopic={workspaceTargetTopic ?? focusedTopic}
        onClose={() => {
          setWorkspaceModalOpen(false);
          setWorkspaceTargetTopic(null);
        }}
      />

      {/* Long-Term Memory Management Modal */}
      <MemoryModal
        open={memoryModalOpen}
        onClose={() => setMemoryModalOpen(false)}
        onSelectTopic={(tid) => void handleSelectTopic(tid)}
      />

      {/* Scheduled Tasks Management Modal */}
      <ScheduledTasksModal
        open={schedulesModalOpen}
        onClose={() => setSchedulesModalOpen(false)}
        topics={topics}
        adapters={adapters}
        onSelectTopic={(tid) => void handleSelectTopic(tid)}
        refreshSignal={schedulesRefreshSignal}
      />

      {/* Server Desktop Takeover Modal */}
      <DesktopTakeoverModal
        open={desktopModalOpen}
        context={desktopContext}
        onClose={() => {
          setDesktopModalOpen(false);
          setDesktopContext(null);
        }}
        onResumeRun={handleResumeRun}
      />

      {/* In-Page Artifact Preview Modal */}
      {artifactPreview && (
        <ArtifactPreviewModal
          items={artifactPreview.items}
          activeIndex={artifactPreview.index}
          onChangeIndex={(nextIndex) =>
            setArtifactPreview((prev) => (prev ? { ...prev, index: nextIndex } : null))
          }
          onClose={() => setArtifactPreview(null)}
        />
      )}

      {/* L3 Geek Log Drawer */}
      <LogDrawer
        run={activeDrawerRun}
        rawLogs={activeDrawerRunId ? rawLogsByRunId[activeDrawerRunId] ?? [] : []}
        onClose={() => setActiveDrawerRunId(null)}
      />

      {/* Cross-Topic Async Toast Stack */}
      <ToastContainer
        toasts={toasts}
        onSelectTopic={handleSelectTopic}
        onDismiss={dismissToast}
      />
    </div>
  );
};

export const App: React.FC = () => {
  const [authStatus, setAuthStatus] = useState<AuthStatusResponse | null>(null);
  const [authChecking, setAuthChecking] = useState(true);

  useEffect(() => {
    let active = true;
    fetchAuthMe()
      .then((status) => {
        if (!active) return;
        setAuthStatus(status);
      })
      .catch(() => {
        if (!active) return;
        // Fallback when backend is unreachable: let workspace surface the connection error
        setAuthStatus({ auth_enabled: false, authenticated: true, username: null });
      })
      .finally(() => {
        if (active) setAuthChecking(false);
      });

    const handleUnauthorized = () => {
      setAuthStatus((prev) =>
        prev && !prev.auth_enabled
          ? prev
          : { auth_enabled: true, authenticated: false, username: null }
      );
    };
    window.addEventListener(AUTH_UNAUTHORIZED_EVENT, handleUnauthorized);
    return () => {
      active = false;
      window.removeEventListener(AUTH_UNAUTHORIZED_EVENT, handleUnauthorized);
    };
  }, []);

  const handleLogout = useCallback(async () => {
    try {
      await logoutSession();
    } catch {
      // Ignore network errors and still clear local auth state
    }
    setAuthStatus({ auth_enabled: true, authenticated: false, username: null });
  }, []);

  if (authChecking) {
    return (
      <div className="h-screen w-screen flex flex-col items-center justify-center bg-[#FAF8F5] text-[#7D756C] gap-3 kiki-paper-bg">
        <KikiAvatar status="idle" animated size="md" />
        <span className="text-xs">正在连接 Kiki...</span>
      </div>
    );
  }

  if (authStatus?.auth_enabled && !authStatus.authenticated) {
    return <LoginPage onLoginSuccess={(status) => setAuthStatus(status)} />;
  }

  return (
    <KikiWorkspace
      authUsername={authStatus?.auth_enabled ? authStatus.username ?? null : null}
      onLogout={authStatus?.auth_enabled ? handleLogout : undefined}
    />
  );
};

export default App;
