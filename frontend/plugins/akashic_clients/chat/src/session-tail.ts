import { userInput, type TimelineMessage } from "./message-timeline";
import { chatHistoryPage } from "./web-chat-data";
import { readTailSnapshot } from "./tail-storage";

/** 回访会话时先展示的尾页快照；只做展示缓存，事实仍以服务端分页与实时帧为准。 */
export interface SessionTail {
  items: TimelineMessage[];
  throughSeq: number;
  beforeSeq: number | null;
  hasMore: boolean;
  deleted: boolean;
  pendingSnapshot?: unknown;
  /** 桌面累计预读长度；窄屏只累计尾页和新增帧的传输字符数（不是堆大小）。 */
  historyCharacters: number;
}

export const SESSION_TAIL_CACHE_LIMIT = 8;
const COMPACT_TAIL_CHARACTERS = 3 * 1024 * 1024;

// 活跃时间线始终完整；只有回访缓存按用户回合边界缩短。超大单轮不拆分，
// 字符预算超限则直接不缓存，下次从服务端取完整页。
export function storeSessionTail(cache: Map<string, SessionTail>, id: string, tail: SessionTail,
  compact: boolean, active: string) {
  cache.delete(id);
  if (compact && tail.historyCharacters > COMPACT_TAIL_CHARACTERS) return;
  cache.set(id, tail);
  let characters = 0;
  if (compact) for (const entry of cache.values()) characters += entry.historyCharacters;
  for (const [key, entry] of cache) {
    if (cache.size <= SESSION_TAIL_CACHE_LIMIT && characters <= COMPACT_TAIL_CHARACTERS) break;
    if (key === active) continue;
    cache.delete(key);
    characters -= entry.historyCharacters;
  }
}

export function appendCompactTail(tail: SessionTail, rows: TimelineMessage[], throughSeq: number, characters: number): SessionTail {
  const items = tail.items.concat(rows);
  let start = Math.max(0, items.length - 50);
  while (start && !userInput(items[start])) start--;
  return {
    ...tail, items: start ? items.slice(start) : items, throughSeq,
    beforeSeq: start ? items[start].seq : tail.beforeSeq, hasMore: start > 0 || tail.hasMore,
    historyCharacters: tail.historyCharacters + characters,
  };
}

export async function storedTail(sessionId: string): Promise<SessionTail | null> {
  const payload = await readTailSnapshot(sessionId);
  if (!payload) return null;
  try {
    const page = chatHistoryPage(payload, "本机会话快照");
    if (page.items.some((row) => row.session_id !== sessionId)
      || (page.items.at(-1)?.seq ?? -1) > page.throughSeq) return null;
    return { ...page, historyCharacters: JSON.stringify(payload).length };
  } catch { return null; }
}

// 回复状态缓存的复用时间窗口。
export const SESSION_TAIL_FRESH_MS = 30_000;
