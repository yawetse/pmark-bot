import "server-only";
import { createPrivateKey, randomUUID, sign } from "node:crypto";
import { open } from "node:fs/promises";
import { getDashboardSession } from "@/lib/server/session";
import { authorizedGroups, HISTORY_CONTRACT, historyView, type HistoryGroup, type HistoryView } from "@/lib/historical-archive-view";

const MAX_INDEX = 2 * 1024 * 1024;
const MAX_BODY = 512 * 1024;
export function historicalArchiveEnabled(): boolean {
  return process.env.HISTORICAL_ARCHIVE_DISPLAY_ENABLED === "true";
}
async function boundedFile(path: string | undefined, max: number): Promise<string> {
  if (!path || !path.startsWith("/")) throw Error("Unavailable");
  const file = await open(path, "r");
  try {
    const info = await file.stat();
    if (!info.isFile() || info.size < 1 || info.size > max) throw Error("Unavailable");
    const bytes = Buffer.alloc(max + 1);
    let used = 0;
    while (used < bytes.length) {
      const { bytesRead } = await file.read(bytes, used, bytes.length - used, null);
      if (!bytesRead) break;
      used += bytesRead;
    }
    if (used > max) throw Error("Unavailable");
    return new TextDecoder("utf-8", { fatal: true }).decode(bytes.subarray(0, used));
  } finally { await file.close(); }
}
async function currentGroups(): Promise<{ subject: string; groups: HistoryGroup[] } | null> {
  if (!historicalArchiveEnabled()) return null;
  try {
    const session = await getDashboardSession();
    if (session.status !== "ok") return null;
    // GitHub login is already verified by the dashboard session. The separate
    // authority must explicitly grant this normalized login for each group.
    const subject = session.session.username.toLowerCase();
    const index = await boundedFile(process.env.HISTORICAL_ARCHIVE_INDEX_FILE, MAX_INDEX);
    return { subject, groups: authorizedGroups(JSON.parse(index), subject) };
  } catch { return null; }
}
export async function listHistoryGroups() {
  const result = await currentGroups();
  // Do not send the full ACL or group revision to the browser.
  return (result?.groups ?? []).map(({ group, runId, completedAt, recordCount }) => ({ group, runId, completedAt, recordCount }));
}
async function token(subject: string) {
  const iss = process.env.HISTORICAL_ARCHIVE_ISSUER;
  const aud = process.env.HISTORICAL_ARCHIVE_AUDIENCE;
  if (!iss || !aud) throw Error("Unavailable");
  const key = createPrivateKey(await boundedFile(process.env.HISTORICAL_ARCHIVE_SIGNING_KEY_FILE, 16384));
  if (key.asymmetricKeyType !== "rsa" || (key.asymmetricKeyDetails?.modulusLength ?? 0) < 2048) throw Error("Unavailable");
  const now = Math.floor(Date.now() / 1000);
  const encode = (v: object) => Buffer.from(JSON.stringify(v)).toString("base64url");
  const payload = [encode({ alg: "RS256", typ: "JWT" }), encode({
    iss, aud, sub: subject, exp: now + 60, iat: now, nbf: now, jti: randomUUID(),
    role: "historical-reader", environment: "production", purpose: HISTORY_CONTRACT,
  })].join(".");
  return payload + "." + sign("RSA-SHA256", Buffer.from(payload), key).toString("base64url");
}
export async function loadHistoryGroup(label: string): Promise<HistoryView> {
  const unavailable: HistoryView = { status: "unavailable" };
  try {
    const before = await currentGroups();
    const group = before?.groups.find(g => g.group === label);
    if (!before || !group) return unavailable;
    // Only the fixed deployment-owned HTTPS origin can receive this dedicated
    // archive credential. Never proxy browser paths, URLs, queries or IDs.
    const origin = new URL(process.env.HISTORICAL_ARCHIVE_READER_ORIGIN ?? "");
    if (origin.protocol !== "https:" || origin.username || origin.password || origin.pathname !== "/" || origin.search || origin.hash)
      return unavailable;
    const response = await fetch(new URL(`/history/production/${group.group}/${group.revision}`, origin), {
      method: "GET", cache: "no-store", redirect: "error",
      signal: AbortSignal.timeout(15000), headers: { Authorization: `Bearer ${await token(before.subject)}` },
    });
    if (!response.ok || !response.body) { await response.body?.cancel(); return unavailable; }
    const reader = response.body.getReader();
    const chunks: Uint8Array[] = [];
    let size = 0;
    try {
      while (true) {
        const chunk = await reader.read();
        if (chunk.done) break;
        size += chunk.value.byteLength;
        if (size > MAX_BODY) return unavailable;
        chunks.push(chunk.value);
      }
    } finally { await reader.cancel(); }
    const parsed = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(chunks)));
    // The independent reader rechecks its catalog and token before release.
    // Recheck dashboard session and the revisioned frontend ACL too.
    const after = await currentGroups();
    if (!after || after.subject !== before.subject ||
        !after.groups.some(g => g.group === label && g.revision === group.revision && g.recordCount === group.recordCount))
      return unavailable;
    return historyView(parsed, group.recordCount);
  } catch { return unavailable; }
}
