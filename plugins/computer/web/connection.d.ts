export function reconnectDelay(attempt: number): number;
export function shouldOpenForActivity(
  lastNotice: number | null,
  noticeId: number,
  active: boolean,
): boolean;
