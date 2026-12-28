import Link from "next/link";
import { notFound } from "next/navigation";
import { historicalArchiveEnabled, listHistoryGroups } from "@/lib/server/historical-archive";

export const dynamic = "force-dynamic";

export default async function ArchivePage() {
  if (!historicalArchiveEnabled()) notFound();
  const groups = await listHistoryGroups();
  return <section className="operator-panel">
    <Link href="/dashboard/activity">Back to activity</Link>
    <h1>Archived scanner history</h1>
    <p className="panel-note">Reviewed rejected market observations, verified from the private archive. This is not the full pipeline record or a replay.</p>
    {groups.length ? <ul>{groups.map(group => <li key={group.group}>
      <Link prefetch={false} href={`/dashboard/activity/archive/${group.group}`}>Scanner run {group.completedAt}</Link>
      {" · "}{group.recordCount.toLocaleString()} archived records
    </li>)}</ul> : <p role="status">No authorized archive groups available.</p>}
  </section>;
}
