import { Card } from "../components/ui";
import { PageHeader } from "../components/PageHeader";
import { ImportFlow } from "./import/ImportFlow";

// The /import page. The flow itself (ImportFlow and its parts under
// ./import/) is the first-run wizard's import step too (decision 204).
export default function ImportPage() {
  return (
    <div className="space-y-6">
      <PageHeader
        title="Import"
        subtitle="Bring history in from a Quicken for Mac data file, a QIF file or a bank's CSV export."
      />
      <Card>
        <ImportFlow />
      </Card>
    </div>
  );
}
