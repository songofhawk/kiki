import React, { useCallback, useEffect, useState } from 'react';
import {
  AlertCircle,
  CalendarClock,
  Check,
  Clock,
  Hash,
  Loader2,
  Pause,
  Pencil,
  Play,
  Plus,
  RotateCw,
  Trash2,
  X,
} from 'lucide-react';
import {
  createScheduledTask,
  deleteScheduledTask,
  fetchScheduledTasks,
  triggerScheduledTaskNow,
  updateScheduledTask,
} from '../api';
import type {
  AdapterInfo,
  ScheduledTask,
  ScheduleType,
  Topic,
} from '../types';

export interface ScheduledTasksModalProps {
  open: boolean;
  onClose: () => void;
  topics: Topic[];
  adapters: AdapterInfo[];
  onSelectTopic?: (topicId: string) => void;
  refreshSignal?: number;
}

const CRON_PRESETS = [
  { label: '每天 09:00', expr: '0 9 * * *' },
  { label: '工作日 09:00', expr: '0 9 * * 1-5' },
  { label: '每天 21:00', expr: '0 21 * * *' },
  { label: '每小时整点', expr: '0 * * * *' },
  { label: '每周一 09:00', expr: '0 9 * * 1' },
];

function toLocalDatetimeInputValue(iso?: string | null): string {
  const date = iso ? new Date(iso) : new Date(Date.now() + 10 * 60 * 1000);
  if (Number.isNaN(date.getTime())) {
    return toLocalDatetimeInputValue(null);
  }
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(
    date.getHours()
  )}:${pad(date.getMinutes())}`;
}

function formatDateTime(iso?: string | null): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  });
}

function formatRuleLabel(task: ScheduledTask): string {
  if (task.schedule_type === 'cron') {
    return `Cron: ${task.cron_expr || '—'}`;
  }
  if (task.schedule_type === 'interval') {
    const sec = task.interval_seconds ?? 0;
    if (sec >= 3600 && sec % 3600 === 0) return `每 ${sec / 3600} 小时`;
    if (sec >= 60 && sec % 60 === 0) return `每 ${sec / 60} 分钟`;
    return `每 ${sec} 秒`;
  }
  return `一次性 · ${formatDateTime(task.run_at)}`;
}

const STATUS_BADGE: Record<string, { label: string; cls: string }> = {
  active: { label: '启用中', cls: 'bg-emerald-50 text-emerald-700 border-emerald-200' },
  paused: { label: '已暂停', cls: 'bg-amber-50 text-amber-700 border-amber-200' },
  completed: { label: '已完成', cls: 'bg-stone-100 text-stone-600 border-stone-200' },
};

export const ScheduledTasksModal: React.FC<ScheduledTasksModalProps> = ({
  open,
  onClose,
  topics,
  adapters,
  onSelectTopic,
  refreshSignal = 0,
}) => {
  const [tasks, setTasks] = useState<ScheduledTask[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [showForm, setShowForm] = useState(false);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [name, setName] = useState('');
  const [prompt, setPrompt] = useState('');
  const [scheduleType, setScheduleType] = useState<ScheduleType>('cron');
  const [cronExpr, setCronExpr] = useState('0 9 * * *');
  const [intervalValue, setIntervalValue] = useState('30');
  const [intervalUnit, setIntervalUnit] = useState<'minutes' | 'hours'>('minutes');
  const [runAtLocal, setRunAtLocal] = useState(() => toLocalDatetimeInputValue());
  const [topicId, setTopicId] = useState('');
  const [agentType, setAgentType] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [triggeringId, setTriggeringId] = useState<string | null>(null);

  const loadTasks = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const list = await fetchScheduledTasks(true);
      setTasks(list);
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载定时任务失败');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!open) return;
    void loadTasks();
  }, [open, refreshSignal, loadTasks]);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [open, onClose]);

  const resetForm = () => {
    setEditingId(null);
    setName('');
    setPrompt('');
    setScheduleType('cron');
    setCronExpr('0 9 * * *');
    setIntervalValue('30');
    setIntervalUnit('minutes');
    setRunAtLocal(toLocalDatetimeInputValue());
    setTopicId('');
    setAgentType('');
    setShowForm(false);
  };

  const openCreateForm = () => {
    resetForm();
    setRunAtLocal(toLocalDatetimeInputValue());
    setShowForm(true);
    setError(null);
    setNotice(null);
  };

  const openEditForm = (task: ScheduledTask) => {
    setEditingId(task.id);
    setName(task.name);
    setPrompt(task.prompt);
    setScheduleType(task.schedule_type);
    setCronExpr(task.cron_expr || '0 9 * * *');
    if (task.interval_seconds) {
      if (task.interval_seconds >= 3600 && task.interval_seconds % 3600 === 0) {
        setIntervalUnit('hours');
        setIntervalValue(String(task.interval_seconds / 3600));
      } else {
        setIntervalUnit('minutes');
        setIntervalValue(String(Math.max(1, Math.round(task.interval_seconds / 60))));
      }
    } else {
      setIntervalUnit('minutes');
      setIntervalValue('30');
    }
    setRunAtLocal(toLocalDatetimeInputValue(task.run_at));
    setTopicId(task.topic_id || '');
    setAgentType(task.agent_type || '');
    setShowForm(true);
    setError(null);
    setNotice(null);
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (submitting) return;
    const cleanName = name.trim();
    const cleanPrompt = prompt.trim();
    if (!cleanName || !cleanPrompt) {
      setError('请填写任务名称和执行指令');
      return;
    }

    const browserTz = Intl.DateTimeFormat().resolvedOptions().timeZone || 'Asia/Shanghai';
    let intervalSeconds: number | undefined;
    let runAtIso: string | undefined;

    if (scheduleType === 'interval') {
      const n = Number(intervalValue);
      if (!Number.isFinite(n) || n <= 0) {
        setError('请输入有效的间隔数值');
        return;
      }
      intervalSeconds = Math.round(n * (intervalUnit === 'hours' ? 3600 : 60));
    } else if (scheduleType === 'once') {
      const parsed = new Date(runAtLocal);
      if (Number.isNaN(parsed.getTime())) {
        setError('请选择有效的执行时间');
        return;
      }
      runAtIso = parsed.toISOString();
    }

    setSubmitting(true);
    setError(null);
    setNotice(null);
    try {
      const payload = {
        name: cleanName,
        prompt: cleanPrompt,
        schedule_type: scheduleType,
        cron_expr: scheduleType === 'cron' ? cronExpr.trim() : null,
        interval_seconds: scheduleType === 'interval' ? intervalSeconds : null,
        run_at: scheduleType === 'once' ? runAtIso : null,
        timezone: browserTz,
        topic_id: topicId || null,
        agent_type: agentType || null,
      };
      if (editingId) {
        const updated = await updateScheduledTask(editingId, payload);
        setTasks((prev) => prev.map((t) => (t.id === updated.id ? updated : t)));
        setNotice(`已更新定时任务「${updated.name}」`);
      } else {
        const created = await createScheduledTask(payload);
        setTasks((prev) => [created, ...prev.filter((t) => t.id !== created.id)]);
        setNotice(`已创建定时任务「${created.name}」`);
      }
      resetForm();
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存定时任务失败');
    } finally {
      setSubmitting(false);
    }
  };

  const handleToggleStatus = async (task: ScheduledTask) => {
    const nextStatus = task.status === 'active' ? 'paused' : 'active';
    setError(null);
    try {
      const updated = await updateScheduledTask(task.id, { status: nextStatus });
      setTasks((prev) => prev.map((t) => (t.id === updated.id ? updated : t)));
    } catch (err) {
      setError(err instanceof Error ? err.message : '切换状态失败');
    }
  };

  const handleTriggerNow = async (task: ScheduledTask) => {
    if (triggeringId) return;
    setTriggeringId(task.id);
    setError(null);
    setNotice(null);
    try {
      const res = await triggerScheduledTaskNow(task.id);
      setTasks((prev) => prev.map((t) => (t.id === res.task.id ? res.task : t)));
      setNotice(`已立即触发「${task.name}」，Kiki 正在后台执行`);
    } catch (err) {
      setError(err instanceof Error ? err.message : '触发执行失败');
    } finally {
      setTriggeringId(null);
    }
  };

  const handleDelete = async (task: ScheduledTask) => {
    setError(null);
    try {
      await deleteScheduledTask(task.id);
      setTasks((prev) => prev.filter((t) => t.id !== task.id));
    } catch (err) {
      setError(err instanceof Error ? err.message : '删除失败');
    }
  };

  if (!open) return null;

  const activeTopics = topics.filter((t) => t.status === 'active' && t.id !== 'topic-general');

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/35 backdrop-blur-[2px] p-4"
      onClick={onClose}
    >
      <div
        className="w-full max-w-2xl max-h-[86vh] bg-[#FAF8F5] border border-[#E2D9CC] rounded-2xl shadow-xl flex flex-col overflow-hidden"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="px-5 py-4 border-b border-[#E8E2D9] flex items-center justify-between gap-3">
          <div className="flex items-center gap-2.5">
            <div className="w-9 h-9 rounded-xl bg-sky-50 border border-sky-200/80 flex items-center justify-center text-sky-700">
              <CalendarClock className="w-4.5 h-4.5" />
            </div>
            <div>
              <h2 className="text-base font-semibold text-[#262422]">定时任务</h2>
              <p className="text-xs text-[#7D756C]">
                到期时由 Kiki 自动在后台执行，也可直接在聊天中口头让 Kiki 创建或管理
              </p>
            </div>
          </div>
          <div className="flex items-center gap-2">
            {!showForm && (
              <button
                type="button"
                onClick={openCreateForm}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl text-xs font-medium bg-[#262422] text-white hover:bg-[#3A3734] transition-colors"
              >
                <Plus className="w-3.5 h-3.5" />
                <span>新建定时任务</span>
              </button>
            )}
            <button
              type="button"
              onClick={onClose}
              className="p-1.5 rounded-lg text-[#7D756C] hover:text-[#262422] hover:bg-[#EDE6DC]"
              aria-label="关闭"
            >
              <X className="w-4 h-4" />
            </button>
          </div>
        </div>

        {/* Notices */}
        {(error || notice) && (
          <div className="px-5 pt-3 space-y-2">
            {error && (
              <div className="flex items-center gap-2 px-3 py-2 rounded-xl bg-rose-50 border border-rose-200 text-xs text-rose-700">
                <AlertCircle className="w-4 h-4 shrink-0" />
                <span>{error}</span>
              </div>
            )}
            {notice && (
              <div className="flex items-center gap-2 px-3 py-2 rounded-xl bg-emerald-50 border border-emerald-200 text-xs text-emerald-700">
                <Check className="w-4 h-4 shrink-0" />
                <span>{notice}</span>
              </div>
            )}
          </div>
        )}

        {/* Create / Edit Form */}
        {showForm && (
          <form
            onSubmit={handleSubmit}
            className="px-5 py-4 border-b border-[#EDE6DC] bg-[#F6F2EC]/70 space-y-3"
          >
            <div className="flex items-center justify-between">
              <span className="text-xs font-semibold text-[#4A443E]">
                {editingId ? '编辑定时任务' : '新建定时任务'}
              </span>
              <button
                type="button"
                onClick={resetForm}
                className="text-xs text-[#7D756C] hover:text-[#262422]"
              >
                取消
              </button>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
              <div>
                <label className="block text-[11px] text-[#7D756C] mb-1">任务名称</label>
                <input
                  type="text"
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="例如：每日 AI 新闻早报"
                  className="w-full px-3 py-1.5 rounded-xl text-xs bg-white border border-[#DED5C8] focus:outline-none focus:border-[#5B7A95]"
                />
              </div>
              <div>
                <label className="block text-[11px] text-[#7D756C] mb-1">调度方式</label>
                <div className="grid grid-cols-3 gap-1 p-0.5 rounded-xl bg-[#ECE6DD]">
                  {(
                    [
                      ['cron', '周期 Cron'],
                      ['interval', '固定间隔'],
                      ['once', '一次性'],
                    ] as const
                  ).map(([val, label]) => (
                    <button
                      key={val}
                      type="button"
                      onClick={() => setScheduleType(val)}
                      className={`py-1 rounded-lg text-[11px] font-medium transition-colors ${
                        scheduleType === val
                          ? 'bg-white text-[#262422] shadow-xs'
                          : 'text-[#6E665E] hover:text-[#262422]'
                      }`}
                    >
                      {label}
                    </button>
                  ))}
                </div>
              </div>
            </div>

            {scheduleType === 'cron' && (
              <div className="space-y-1.5">
                <label className="block text-[11px] text-[#7D756C]">
                  Cron 表达式（分 时 日 月 周）
                </label>
                <input
                  type="text"
                  value={cronExpr}
                  onChange={(e) => setCronExpr(e.target.value)}
                  placeholder="0 9 * * *"
                  className="w-full px-3 py-1.5 rounded-xl text-xs font-mono bg-white border border-[#DED5C8] focus:outline-none focus:border-[#5B7A95]"
                />
                <div className="flex flex-wrap gap-1.5">
                  {CRON_PRESETS.map((p) => (
                    <button
                      key={p.expr}
                      type="button"
                      onClick={() => setCronExpr(p.expr)}
                      className="px-2 py-0.5 rounded-lg text-[11px] bg-white border border-[#E2D9CC] text-[#5A534C] hover:border-[#5B7A95] hover:text-[#262422]"
                    >
                      {p.label}
                    </button>
                  ))}
                </div>
              </div>
            )}

            {scheduleType === 'interval' && (
              <div className="flex items-center gap-2">
                <span className="text-xs text-[#5A534C]">每隔</span>
                <input
                  type="number"
                  min={1}
                  value={intervalValue}
                  onChange={(e) => setIntervalValue(e.target.value)}
                  className="w-24 px-3 py-1.5 rounded-xl text-xs bg-white border border-[#DED5C8] focus:outline-none focus:border-[#5B7A95]"
                />
                <select
                  value={intervalUnit}
                  onChange={(e) => setIntervalUnit(e.target.value as 'minutes' | 'hours')}
                  className="px-2.5 py-1.5 rounded-xl text-xs bg-white border border-[#DED5C8] focus:outline-none focus:border-[#5B7A95]"
                >
                  <option value="minutes">分钟</option>
                  <option value="hours">小时</option>
                </select>
                <span className="text-xs text-[#5A534C]">执行一次</span>
              </div>
            )}

            {scheduleType === 'once' && (
              <div>
                <label className="block text-[11px] text-[#7D756C] mb-1">执行时间</label>
                <input
                  type="datetime-local"
                  value={runAtLocal}
                  onChange={(e) => setRunAtLocal(e.target.value)}
                  className="w-full sm:w-64 px-3 py-1.5 rounded-xl text-xs bg-white border border-[#DED5C8] focus:outline-none focus:border-[#5B7A95]"
                />
              </div>
            )}

            <div>
              <label className="block text-[11px] text-[#7D756C] mb-1">
                到期执行指令（Kiki 会按此指令自动完成任务并汇报结果）
              </label>
              <textarea
                rows={2}
                value={prompt}
                onChange={(e) => setPrompt(e.target.value)}
                placeholder="例如：联网搜索过去 24 小时最重要的 5 条 AI 行业新闻，整理成简明中文早报。"
                className="w-full px-3 py-2 rounded-xl text-xs bg-white border border-[#DED5C8] focus:outline-none focus:border-[#5B7A95] resize-none"
              />
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
              <div>
                <label className="block text-[11px] text-[#7D756C] mb-1">归属话题（可选）</label>
                <select
                  value={topicId}
                  onChange={(e) => setTopicId(e.target.value)}
                  className="w-full px-2.5 py-1.5 rounded-xl text-xs bg-white border border-[#DED5C8] focus:outline-none focus:border-[#5B7A95]"
                >
                  <option value="">首次触发时自动创建专属话题</option>
                  {activeTopics.map((t) => (
                    <option key={t.id} value={t.id}>
                      #{t.title}
                    </option>
                  ))}
                </select>
              </div>
              <div>
                <label className="block text-[11px] text-[#7D756C] mb-1">执行引擎（可选）</label>
                <select
                  value={agentType}
                  onChange={(e) => setAgentType(e.target.value)}
                  className="w-full px-2.5 py-1.5 rounded-xl text-xs bg-white border border-[#DED5C8] focus:outline-none focus:border-[#5B7A95]"
                >
                  <option value="">跟随系统默认</option>
                  {adapters.map((a) => (
                    <option key={a.id} value={a.id}>
                      {a.name}
                    </option>
                  ))}
                </select>
              </div>
            </div>

            <div className="flex justify-end gap-2 pt-1">
              <button
                type="button"
                onClick={resetForm}
                className="px-3 py-1.5 rounded-xl text-xs text-[#6E665E] hover:bg-[#EAE3D9]"
              >
                取消
              </button>
              <button
                type="submit"
                disabled={submitting}
                className="inline-flex items-center gap-1.5 px-4 py-1.5 rounded-xl text-xs font-medium bg-[#262422] text-white hover:bg-[#3A3734] disabled:opacity-50"
              >
                {submitting && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
                <span>{editingId ? '保存修改' : '创建任务'}</span>
              </button>
            </div>
          </form>
        )}

        {/* Task List */}
        <div className="flex-1 overflow-y-auto px-5 py-4 space-y-2.5">
          {loading && tasks.length === 0 ? (
            <div className="py-12 flex items-center justify-center gap-2 text-xs text-[#8C8378]">
              <Loader2 className="w-4 h-4 animate-spin" />
              <span>加载定时任务中...</span>
            </div>
          ) : tasks.length === 0 ? (
            <div className="py-12 text-center space-y-2">
              <Clock className="w-8 h-8 text-[#C4B9AA] mx-auto" />
              <p className="text-sm font-medium text-[#5A534C]">还没有定时任务</p>
              <p className="text-xs text-[#8C8378] max-w-sm mx-auto leading-relaxed">
                你可以点击右上角新建，或者直接在聊天框对 Kiki 说：「每天早上 9 点帮我搜一下 AI 最新动态」
              </p>
            </div>
          ) : (
            tasks.map((task) => {
              const badge = STATUS_BADGE[task.status] ?? STATUS_BADGE.completed;
              const isTriggering = triggeringId === task.id;
              return (
                <div
                  key={task.id}
                  className="p-3.5 rounded-xl bg-white border border-[#E6DFD5] hover:border-[#D6CCBE] transition-colors space-y-2"
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0 space-y-1">
                      <div className="flex items-center flex-wrap gap-1.5">
                        <span className="text-sm font-semibold text-[#262422] truncate">
                          {task.name}
                        </span>
                        <span
                          className={`px-1.5 py-0.5 rounded-md text-[10px] font-medium border ${badge.cls}`}
                        >
                          {badge.label}
                        </span>
                        <span className="px-1.5 py-0.5 rounded-md text-[10px] bg-[#F5F1EB] text-[#6E665E] border border-[#E6DFD5] font-mono">
                          {formatRuleLabel(task)}
                        </span>
                      </div>
                      <p className="text-xs text-[#5A534C] leading-relaxed whitespace-pre-wrap break-words">
                        {task.prompt}
                      </p>
                    </div>

                    <div className="flex items-center gap-1 shrink-0">
                      <button
                        type="button"
                        onClick={() => void handleTriggerNow(task)}
                        disabled={isTriggering}
                        title="立即执行一次"
                        className="p-1.5 rounded-lg text-[#5A534C] hover:text-sky-700 hover:bg-sky-50 disabled:opacity-50"
                      >
                        {isTriggering ? (
                          <Loader2 className="w-3.5 h-3.5 animate-spin" />
                        ) : (
                          <Play className="w-3.5 h-3.5" />
                        )}
                      </button>
                      {task.status !== 'completed' && (
                        <button
                          type="button"
                          onClick={() => void handleToggleStatus(task)}
                          title={task.status === 'active' ? '暂停' : '恢复'}
                          className="p-1.5 rounded-lg text-[#5A534C] hover:text-amber-700 hover:bg-amber-50"
                        >
                          {task.status === 'active' ? (
                            <Pause className="w-3.5 h-3.5" />
                          ) : (
                            <RotateCw className="w-3.5 h-3.5" />
                          )}
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={() => openEditForm(task)}
                        title="编辑"
                        className="p-1.5 rounded-lg text-[#5A534C] hover:text-[#262422] hover:bg-[#F3EEE6]"
                      >
                        <Pencil className="w-3.5 h-3.5" />
                      </button>
                      <button
                        type="button"
                        onClick={() => void handleDelete(task)}
                        title="删除"
                        className="p-1.5 rounded-lg text-[#5A534C] hover:text-rose-700 hover:bg-rose-50"
                      >
                        <Trash2 className="w-3.5 h-3.5" />
                      </button>
                    </div>
                  </div>

                  <div className="flex items-center flex-wrap gap-x-3 gap-y-1 text-[11px] text-[#8C8378] pt-1 border-t border-[#F2ECE4]">
                    <span>下次执行：{formatDateTime(task.next_run_at)}</span>
                    <span>已执行：{task.run_count} 次</span>
                    {task.last_run_at && (
                      <span>
                        上次：{formatDateTime(task.last_run_at)}
                        {task.last_run_status ? ` (${task.last_run_status})` : ''}
                      </span>
                    )}
                    {task.topic_id && task.topic_title && (
                      <button
                        type="button"
                        onClick={() => {
                          onSelectTopic?.(task.topic_id!);
                          onClose();
                        }}
                        className="inline-flex items-center gap-0.5 text-[#5B7A95] hover:underline"
                      >
                        <Hash className="w-3 h-3" />
                        <span>{task.topic_title}</span>
                      </button>
                    )}
                  </div>
                </div>
              );
            })
          )}
        </div>
      </div>
    </div>
  );
};

export default ScheduledTasksModal;
