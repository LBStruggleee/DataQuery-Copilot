/** 将 ISO 时间戳格式化为本地 YYYY-MM-DD HH:mm:ss；无效值安全回退。 */
export function formatLocalDateTime(iso?: string | null): string {
  const raw = (iso ?? "").trim();
  if (!raw) return "—";
  const parsed = new Date(raw);
  if (Number.isNaN(parsed.getTime())) return raw;
  const pad = (n: number) => String(n).padStart(2, "0");
  const y = parsed.getFullYear();
  const m = pad(parsed.getMonth() + 1);
  const d = pad(parsed.getDate());
  const hh = pad(parsed.getHours());
  const mm = pad(parsed.getMinutes());
  const ss = pad(parsed.getSeconds());
  return `${y}-${m}-${d} ${hh}:${mm}:${ss}`;
}
