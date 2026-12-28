import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { buildActivityStageDetail } from "../../frontend/lib/dashboard-activity-detail.ts";

const { original, projected } = JSON.parse(readFileSync(0, "utf8"));
const stage = { key: "promising", label: "Looked promising", value: 1, detail: "Fixture" };
function detail(items) {
  return {
    environment: "production",
    run: { steps: [{ key: "scanner", message: "Fixture", decisions: {} }],
           metadata: { candidateCount: 3, scannerAcceptedCount: 1 } },
    records: [{ stepKey: "scanner", stepLabel: "Scanner",
                recordIds: items.map(x => x.id), recordCount: items.length, items }]
  };
}
const before = buildActivityStageDetail(stage, detail(original));
const after = buildActivityStageDetail(stage, detail(projected));
assert.deepEqual(after, before);
assert.equal(after.rows.length, 1);
assert.equal(after.rows[0].strategies, "fixture");
assert.equal(after.recordCountNote, undefined);
const rejected = projected.filter(x => x.record.status === "rejected");
assert.equal(buildActivityStageDetail({...stage, value: 0}, detail(rejected)).rows.length, 0);
console.log("activity UI parity passed");
