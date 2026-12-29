export const HISTORY_CONTRACT = "historical-linked-record-display";
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const SHA = /^[a-f0-9]{64}$/;
const SUBJECT = /^[a-z0-9][a-z0-9-]{0,38}$/;
export type HistoryGroup = {
  group: string; revision: string; runId: string; completedAt: string;
  recordCount: number; subjects: string[];
};
type HistoryRecord = {
  id: string; display_name: string; status: "rejected"; refusal_reason: string | null; created_at: string;
};
export type HistoryView =
  | { status: "unavailable" }
  | { status: "complete" | "partial"; total: number; omitted: number; records: HistoryRecord[] };

function object(value: unknown, keys: string[]): value is Record<string, unknown> {
  return !!value && typeof value === "object" && !Array.isArray(value)
    && Object.keys(value).length === keys.length && keys.every(k => Object.hasOwn(value, k));
}
function boundedText(value: unknown, max: number): value is string {
  return typeof value === "string" && value.length > 0 && value.length <= max;
}
function utc(value: unknown): value is string {
  return boundedText(value, 40) && /(?:Z|\+00:00)$/.test(value) && Number.isFinite(Date.parse(value));
}
export function authorizedGroups(value: unknown, subject: string): HistoryGroup[] {
  if (!SUBJECT.test(subject) || !object(value, ["schema", "groups"]) ||
      value.schema !== "archive-display-index/v1" || !Array.isArray(value.groups) || value.groups.length > 1000) return [];
  const seen = new Set<string>();
  const groups: HistoryGroup[] = [];
  for (const v of value.groups) {
    if (!object(v, ["group", "revision", "runId", "completedAt", "recordCount", "subjects"]) ||
        typeof v.runId !== "string" || !UUID.test(v.runId) || v.group !== `run-${v.runId}-scanner` ||
        typeof v.revision !== "string" || !SHA.test(v.revision) || !utc(v.completedAt) ||
        typeof v.recordCount !== "number" || !Number.isInteger(v.recordCount) || v.recordCount < 1 || v.recordCount > 1000 ||
        !Array.isArray(v.subjects) || v.subjects.length < 1 || v.subjects.length > 1000 ||
        !v.subjects.every(s => typeof s === "string" && SUBJECT.test(s)) ||
        new Set(v.subjects).size !== v.subjects.length || seen.has(v.group)) return [];
    seen.add(v.group);
    if (v.subjects.includes(subject)) groups.push(v as HistoryGroup);
  }
  return groups;
}
export function historyView(value: unknown, expected: number): HistoryView {
  const unavailable: HistoryView = { status: "unavailable" };
  const displayed = Math.min(expected, 25);
  if (!Number.isInteger(expected) || expected < 1 || expected > 1000 ||
      !object(value, ["contract", "status", "recordCount", "displayedCount", "omittedCount", "records"]) ||
      value.contract !== HISTORY_CONTRACT || value.status !== (expected > 25 ? "partial" : "complete") ||
      value.recordCount !== expected || value.displayedCount !== displayed ||
      value.omittedCount !== expected - displayed || !Array.isArray(value.records) || value.records.length !== displayed)
    return unavailable;
  const records: HistoryRecord[] = [];
  const seen = new Set<string>();
  for (const item of value.records) {
    if (!object(item, ["table", "id", "source", "record"]) || item.table !== "shared.scanner_candidates" ||
        item.source !== "verified_archive" || typeof item.id !== "string" || !UUID.test(item.id) || seen.has(item.id) ||
        !object(item.record, ["id", "display_name", "status", "refusal_reason", "created_at"])) return unavailable;
    const row = item.record;
    if (row.id !== item.id || row.status !== "rejected" || !boundedText(row.display_name, 4096) ||
        !(row.refusal_reason === null || (typeof row.refusal_reason === "string" && row.refusal_reason.length <= 4096)) ||
        !utc(row.created_at)) return unavailable;
    seen.add(item.id);
    records.push(row as HistoryRecord);
  }
  return { status: expected > 25 ? "partial" : "complete", total: expected, omitted: expected - displayed, records };
}
