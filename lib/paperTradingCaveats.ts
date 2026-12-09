// Strategy-specific disclosure, independent of regenerated trading snapshots.
export function implementationFixDate(strategyId: string): string | undefined {
  return strategyId === "gen0194" ? "2026-10-15" : undefined;
}

export const IMPLEMENTATION_WARNING_COLOR = "#f59e42";
export const IMPLEMENTATION_WARNING_LABEL = "Major fixes · Oct 15";
export const IMPLEMENTATION_WARNING_NOTE =
  "Live paper-trading from deployment until October 15, 2026 was likely affected by implementation bugs, including excessive rebalancing and accounting/data issues. Major fixes were completed on October 15; earlier results should be interpreted with caution. This does not imply later results are bug-free.";

// Clamp shading to the visible window; never move the marker into a
// date range which does not contain the actual implementation-fix date.
export function implementationWarningWindow(
  dates: string[],
  liveSince?: string,
  fixDate?: string,
): { marker: string | null; affected: [string, string] | null } {
  const first = dates[0];
  const last = dates.at(-1);
  if (!first || !last || !liveSince || !fixDate || fixDate <= liveSince) {
    return { marker: null, affected: null };
  }
  const marker = first <= fixDate && fixDate <= last
    ? dates.find((date) => date >= fixDate) ?? null
    : null;
  const start = dates.find((date) => date >= liveSince && date < fixDate);
  const end = marker ?? dates.filter((date) => date < fixDate).at(-1);
  return { marker, affected: start && end && start <= end ? [start, end] : null };
}
