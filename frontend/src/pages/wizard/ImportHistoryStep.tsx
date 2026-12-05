import { Button, Card, CardTitle } from "../../components/ui";
import { ImportFlow } from "../import/ImportFlow";

/** Step 5 (optional): the Import page's flow, the same component (decision
 * 204), for a Quicken mover's first hour. `onDone` fires after an import's
 * "Done" or on skip. */
export function ImportHistoryStep({ onDone }: { onDone: () => void }) {
  return (
    <Card>
      <CardTitle>Import history (optional)</CardTitle>
      <p className="mb-4 text-sm text-muted-foreground">
        Bring history in from a Quicken for Mac data file, a QIF file or a bank's CSV export. You can do this later
        from the Import page.
      </p>
      <ImportFlow onDone={onDone} />
      <div className="mt-4">
        <Button variant="ghost" onClick={() => onDone()}>
          Skip for now
        </Button>
      </div>
    </Card>
  );
}
