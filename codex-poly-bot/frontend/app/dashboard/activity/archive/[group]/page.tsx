import Link from "next/link";
import { notFound } from "next/navigation";
import { historicalArchiveEnabled, loadHistoryGroup } from "@/lib/server/historical-archive";

export const dynamic = "force-dynamic";
export default async function HistoricalGroupPage({ params }: { params: Promise<{ group: string }> }) {
  if (!historicalArchiveEnabled()) notFound();
  const { group } = await params;
  const result = await loadHistoryGroup(group);
  return <section className="operator-panel">
    <Link href="/dashboard/activity/archive">Back to archived scanner history</Link>
    <h1>Archived scanner records</h1>
    <p className="panel-note">Read-only verified archive. Rejected records only; not the full pipeline detail.</p>
    {result.status === "unavailable" ? <p role="status">Archived history unavailable. No records were returned.</p> : <>
      <p role="status">{result.status === "complete" ? "Complete" : "Partial display"}: verified {result.total.toLocaleString()} archived records; showing {result.records.length.toLocaleString()}. {result.omitted > 0 ? `${result.omitted.toLocaleString()} verified records omitted by the display limit.` : ""}</p>
      <div style={{ overflowX: "auto" }}>
        <table style={{ width: "100%", textAlign: "left", borderCollapse: "collapse" }}>
          <thead><tr>{["Market", "Status", "Reason", "Recorded (UTC)"].map(label => <th key={label} scope="col" style={{ padding: 12, borderBottom: "1px solid currentColor" }}>{label}</th>)}</tr></thead>
          <tbody>{result.records.map(row => <tr key={row.id}>
            {[row.display_name, row.status, row.refusal_reason ?? "Not recorded", row.created_at].map((value, i) => <td key={i} style={{ padding: 12, borderBottom: "1px solid currentColor", overflowWrap: "anywhere" }}>{value}</td>)}
          </tr>)}</tbody>
        </table>
      </div>
    </>}
  </section>;
}
