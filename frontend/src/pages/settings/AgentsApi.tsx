import { useIsAdmin } from "../../lib/useIsAdmin";
import { ReachSummary } from "./Reachability";
import Tokens from "./Tokens";

/** Settings -> Agents & API -> Tokens (#542, #771): connect an agent and
 * manage its API tokens. A member sees the tokens they may use (GET/DELETE
 * /tokens). Privacy with agents is a per-call choice the agent makes
 * (`withhold`, #613), not a setting; the audit log shows when it was used.
 * An admin also sees where agents connect and anything about that address
 * that would stop them; the whole picture of how Purser is reached, and how
 * to change it, is under General (#771). The section's other tabs are the
 * browser sign-ins and, for an admin, the agents' event subscriptions (#721)
 * and Ask me before (#722, #779). */
export default function AgentsApi() {
  const isAdmin = useIsAdmin();
  return (
    <div className="space-y-6">
      {isAdmin && <ReachSummary />}
      <Tokens part="api" />
    </div>
  );
}
