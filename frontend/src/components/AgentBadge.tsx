import React, { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { AlertCircle, Cpu, Sparkles, Terminal, Zap } from 'lucide-react';
import type { AdapterInfo, Message, RunStatus, SessionRun } from '../types';

export interface AgentBadgeProps {
  message: Message;
  sessionRun?: SessionRun | null;
  steeredRun?: SessionRun | null;
  ackRun?: SessionRun | null;
  adaptersById?: Record<string, AdapterInfo>;
  compact?: boolean;
}

const SHORT_ADAPTER_NAMES: Record<string, string> = {
  internal_agent: 'Kiki 内置',
  codex: 'Codex',
  claude_code: 'Claude Code',
  antigravity: 'Antigravity',
  deepseek_harness: 'DeepSeek',
  zcode: 'ZCode',
  kcode: 'Kcode',
  qoder: 'Qoder',
  workbuddy: 'WorkBuddy',
};

const EXTERNAL_AGENT_PALETTE = [
  'bg-[#EFEBF6] text-[#55447D] border-[#D7CEE8]',
  'bg-[#EAF4F3] text-[#2F6461] border-[#C4E1DE]',
  'bg-[#F5EBF0] text-[#7D415E] border-[#E5CCD8]',
  'bg-[#F5F2E4] text-[#746227] border-[#E3DCB8]',
];

const THINKING_LABELS: Record<string, string> = {
  low: '低 (low)',
  medium: '中 (medium)',
  high: '高 (high)',
};

const RUN_STATUS_LABELS: Record<RunStatus, string> = {
  queued: '排队中',
  running: '运行中',
  waiting_input: '等待人工确认',
  completed: '已完成',
  failed: '执行失败',
  cancelled: '已取消',
};

function getShortAdapterName(agentType: string, adapter?: AdapterInfo): string {
  if (SHORT_ADAPTER_NAMES[agentType]) {
    return SHORT_ADAPTER_NAMES[agentType];
  }
  if (adapter?.name) {
    const cleaned = adapter.name.replace(/\s*\([^)]*\)\s*$/, '').trim();
    return cleaned || adapter.name;
  }
  return agentType;
}

function getAgentToneClass(agentType: string): string {
  if (agentType === 'internal_agent') {
    return 'bg-[#EAF0F5] text-[#3B5972] border-[#C9DAE8]';
  }
  if (agentType === 'codex') {
    return 'bg-[#ECF3EC] text-[#355E3F] border-[#C7DFCB]';
  }
  if (agentType === 'claude_code') {
    return 'bg-[#F7EFE6] text-[#8A5628] border-[#E7D3BC]';
  }
  let hash = 0;
  for (let i = 0; i < agentType.length; i += 1) {
    hash = (hash * 31 + agentType.charCodeAt(i)) >>> 0;
  }
  return EXTERNAL_AGENT_PALETTE[hash % EXTERNAL_AGENT_PALETTE.length];
}

interface ResolvedBadgeInfo {
  label: string;
  fullName: string;
  engineId: string;
  sourceLabel: string;
  toneClass: string;
  icon: 'sparkles' | 'terminal' | 'cpu' | 'zap' | 'error';
  modelUsed?: string | null;
  thinkingLevel?: string | null;
  runStatus?: RunStatus | null;
}

function resolveBadgeInfo(
  message: Message,
  sessionRun: SessionRun | null | undefined,
  steeredRun: SessionRun | null | undefined,
  ackRun: SessionRun | null | undefined,
  adaptersById: Record<string, AdapterInfo>
): ResolvedBadgeInfo | null {
  if (message.role === 'system' || message.metadata?.optimistic) {
    return null;
  }

  const meta = message.metadata ?? {};
  const source = typeof meta.source === 'string' ? meta.source : '';
  const path = typeof meta.path === 'string' ? meta.path : '';
  const linkedRun = sessionRun ?? steeredRun ?? ackRun ?? null;
  const rawAgentType =
    (typeof meta.agent_type === 'string' && meta.agent_type.trim()) ||
    linkedRun?.agent_type ||
    '';
  const adapter = rawAgentType ? adaptersById[rawAgentType] : undefined;
  const modelUsed =
    typeof meta.model_used === 'string' && meta.model_used.trim()
      ? meta.model_used.trim()
      : null;
  const thinkingLevel =
    typeof meta.thinking_level_used === 'string' && meta.thinking_level_used.trim()
      ? meta.thinking_level_used.trim()
      : null;

  if (message.role === 'assistant') {
    if (source === 'heavy_ack') {
      const targetName = rawAgentType
        ? adapter?.name || getShortAdapterName(rawAgentType, adapter)
        : null;
      return {
        label: '快速确认',
        fullName: targetName ? `快速确认 → ${targetName}` : '快速确认 (Heavy-Ack)',
        engineId: rawAgentType || 'heavy_ack',
        sourceLabel:
          meta.ack_kind === 'steer'
            ? '补充指令确认'
            : meta.ack_kind === 'hitl_resume'
              ? '恢复执行确认'
              : '后台任务受理确认',
        toneClass: 'bg-[#F1F3F5] text-[#576775] border-[#DCE2E8]',
        icon: 'zap',
        runStatus: linkedRun?.status ?? null,
      };
    }

    if (source === 'heavy_agent_error') {
      const shortName = rawAgentType
        ? getShortAdapterName(rawAgentType, adapter)
        : '后台引擎';
      return {
        label: `${shortName} · 失败`,
        fullName: adapter?.name || shortName,
        engineId: rawAgentType || 'heavy',
        sourceLabel: '后台任务执行失败',
        toneClass: 'bg-rose-50 text-rose-700 border-rose-200',
        icon: 'error',
        modelUsed,
        thinkingLevel,
        runStatus: linkedRun?.status ?? 'failed',
      };
    }

    if (source === 'heavy_agent_interim') {
      const shortName = rawAgentType
        ? getShortAdapterName(rawAgentType, adapter)
        : '后台引擎';
      return {
        label: `${shortName} · 进度`,
        fullName: adapter?.name || shortName,
        engineId: rawAgentType || 'heavy',
        sourceLabel: '后台任务阶段汇报',
        toneClass: rawAgentType
          ? getAgentToneClass(rawAgentType)
          : 'bg-[#EAF0F5] text-[#3B5972] border-[#C9DAE8]',
        icon: rawAgentType === 'internal_agent' ? 'sparkles' : 'terminal',
        modelUsed,
        thinkingLevel,
        runStatus: linkedRun?.status ?? null,
      };
    }

    if (rawAgentType) {
      const shortName = getShortAdapterName(rawAgentType, adapter);
      return {
        label: shortName,
        fullName: adapter?.name || shortName,
        engineId: rawAgentType,
        sourceLabel: '后台引擎回复',
        toneClass: getAgentToneClass(rawAgentType),
        icon:
          rawAgentType === 'internal_agent'
            ? 'sparkles'
            : adapter?.category === 'cli' || rawAgentType === 'codex' || rawAgentType === 'claude_code'
              ? 'terminal'
              : 'cpu',
        modelUsed,
        thinkingLevel,
        runStatus: linkedRun?.status ?? null,
      };
    }

    return {
      label: '快速回复',
      fullName: '快速回复 (Fast-Path)',
      engineId: 'fast',
      sourceLabel: '前台快速对话',
      toneClass: 'bg-[#F4F0E9] text-[#6E665D] border-[#E4DDD2]',
      icon: 'zap',
      modelUsed,
    };
  }

  // User message
  if (rawAgentType) {
    const shortName = getShortAdapterName(rawAgentType, adapter);
    const isSteered = Boolean(meta.steered_run_id && !sessionRun);
    return {
      label: shortName,
      fullName: adapter?.name || shortName,
      engineId: rawAgentType,
      sourceLabel: isSteered ? '已并入进行中任务' : '已派发后台任务',
      toneClass: getAgentToneClass(rawAgentType),
      icon:
        rawAgentType === 'internal_agent'
          ? 'sparkles'
          : adapter?.category === 'cli' || rawAgentType === 'codex' || rawAgentType === 'claude_code'
            ? 'terminal'
            : 'cpu',
      runStatus: linkedRun?.status ?? null,
    };
  }

  if (path === 'fast') {
    return {
      label: '快速回复',
      fullName: '快速回复 (Fast-Path)',
      engineId: 'fast',
      sourceLabel: '前台快速对话',
      toneClass: 'bg-[#F4F0E9] text-[#6E665D] border-[#E4DDD2]',
      icon: 'zap',
    };
  }

  return null;
}

export const AgentBadge: React.FC<AgentBadgeProps> = ({
  message,
  sessionRun,
  steeredRun,
  ackRun,
  adaptersById = {},
  compact = true,
}) => {
  const triggerRef = useRef<HTMLSpanElement | null>(null);
  const [hovered, setHovered] = useState(false);
  const [tooltipPos, setTooltipPos] = useState<{
    top: number;
    left: number;
    placement: 'bottom' | 'top';
  } | null>(null);

  const info = resolveBadgeInfo(
    message,
    sessionRun,
    steeredRun,
    ackRun,
    adaptersById
  );

  useLayoutEffect(() => {
    if (!hovered || !triggerRef.current) {
      setTooltipPos(null);
      return;
    }
    const updatePosition = () => {
      if (!triggerRef.current) return;
      const rect = triggerRef.current.getBoundingClientRect();
      const tipWidth = 236;
      const center = rect.left + rect.width / 2;
      const left = Math.max(
        10,
        Math.min(center - tipWidth / 2, window.innerWidth - tipWidth - 10)
      );
      const showAbove = window.innerHeight - rect.bottom < 140 && rect.top > 140;
      const top = showAbove ? rect.top - 6 : rect.bottom + 6;
      setTooltipPos({ top, left, placement: showAbove ? 'top' : 'bottom' });
    };
    updatePosition();
    window.addEventListener('scroll', updatePosition, true);
    window.addEventListener('resize', updatePosition);
    return () => {
      window.removeEventListener('scroll', updatePosition, true);
      window.removeEventListener('resize', updatePosition);
    };
  }, [hovered]);

  useEffect(() => {
    if (!hovered) return;
    const hide = () => setHovered(false);
    window.addEventListener('blur', hide);
    return () => window.removeEventListener('blur', hide);
  }, [hovered]);

  if (!info) return null;

  const plainTooltipLines = [
    `引擎: ${info.fullName} (${info.engineId})`,
    `来源: ${info.sourceLabel}`,
    info.modelUsed ? `模型: ${info.modelUsed}` : null,
    info.thinkingLevel
      ? `思考强度: ${THINKING_LABELS[info.thinkingLevel] ?? info.thinkingLevel}`
      : null,
    info.runStatus ? `状态: ${RUN_STATUS_LABELS[info.runStatus] ?? info.runStatus}` : null,
  ].filter(Boolean);

  const renderIcon = () => {
    const cls = 'w-2.5 h-2.5 shrink-0 opacity-80';
    switch (info.icon) {
      case 'sparkles':
        return <Sparkles className={cls} />;
      case 'terminal':
        return <Terminal className={cls} />;
      case 'error':
        return <AlertCircle className={cls} />;
      case 'zap':
        return <Zap className={cls} />;
      default:
        return <Cpu className={cls} />;
    }
  };

  return (
    <>
      <span
        ref={triggerRef}
        tabIndex={0}
        onMouseEnter={() => setHovered(true)}
        onMouseLeave={() => setHovered(false)}
        onFocus={() => setHovered(true)}
        onBlur={() => setHovered(false)}
        title={plainTooltipLines.join('\n')}
        className={`inline-flex items-center gap-1 rounded-full border font-medium select-none cursor-default transition-colors ${info.toneClass} ${
          compact ? 'px-2 py-0.5 text-[11px] leading-tight' : 'px-2.5 py-0.5 text-xs'
        }`}
      >
        {renderIcon()}
        <span className="truncate max-w-[120px]">{info.label}</span>
      </span>

      {hovered &&
        tooltipPos &&
        createPortal(
          <div
            role="tooltip"
            style={{
              top: tooltipPos.top,
              left: tooltipPos.left,
              transform: tooltipPos.placement === 'top' ? 'translateY(-100%)' : undefined,
            }}
            className="fixed z-[110] w-[236px] pointer-events-none rounded-xl bg-[#262422] text-[#FAF8F5] border border-[#3C3834] shadow-xl shadow-stone-950/20 px-3 py-2 text-[11px] leading-snug space-y-1"
          >
            <div className="font-semibold text-[#FAF8F5] flex items-center justify-between gap-2">
              <span className="truncate">{info.fullName}</span>
              <span className="font-mono text-[10px] px-1.5 py-0.5 rounded bg-white/10 text-[#D8D0C5] shrink-0">
                {info.engineId}
              </span>
            </div>
            <div className="text-[#C8BFB3] flex items-center justify-between gap-2">
              <span>来源</span>
              <span className="text-[#FAF8F5] truncate">{info.sourceLabel}</span>
            </div>
            {info.modelUsed && (
              <div className="text-[#C8BFB3] flex items-center justify-between gap-2">
                <span className="shrink-0">模型</span>
                <span className="font-mono text-[10px] text-[#FAF8F5] truncate">
                  {info.modelUsed}
                </span>
              </div>
            )}
            {info.thinkingLevel && (
              <div className="text-[#C8BFB3] flex items-center justify-between gap-2">
                <span>思考强度</span>
                <span className="text-[#FAF8F5]">
                  {THINKING_LABELS[info.thinkingLevel] ?? info.thinkingLevel}
                </span>
              </div>
            )}
            {info.runStatus && (
              <div className="text-[#C8BFB3] flex items-center justify-between gap-2">
                <span>任务状态</span>
                <span className="text-[#FAF8F5]">
                  {RUN_STATUS_LABELS[info.runStatus] ?? info.runStatus}
                </span>
              </div>
            )}
          </div>,
          document.body
        )}
    </>
  );
};

export default AgentBadge;
