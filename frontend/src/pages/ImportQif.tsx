import { Card } from "../components/ui";
import { PageHeader } from "../components/PageHeader";
import { ImportPanel } from "./import/ImportPanel";

// The /import page. The flow itself (ImportPanel and its parts under
// ./import/) is shared with the first-run wizard's import step.
export default function ImportQif() {
  return (
    <div className="space-y-6">
      <PageHeader
        title="Import bank history"
        subtitle="Bring years of history in from a Quicken (QIF) or CSV bank export (Quicken CSV or Amex activity)."
      />
      <Card>
        <p className="mb-4 text-sm text-muted-foreground">
          Re-importing is always safe (idempotent), transfers between accounts link instead of
          duplicating, and a per-account cutoff hands the recent window to your SimpleFIN feed.
        </p>
        <ImportPanel />
      </Card>
    </div>
  );
}
