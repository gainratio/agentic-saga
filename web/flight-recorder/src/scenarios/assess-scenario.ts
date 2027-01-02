import { evaluateProof } from "../proof/evaluate-proof";
import { evaluateRecovery, terminalVerified } from "../proof/evaluate-recovery";
import type { RunTrace, TraceEvent } from "../trace/schema";
import type { ScenarioIndexEntry } from "./schema";

export interface ScenarioAssessment {
  readonly state: "passed" | "failed" | "pending" | "unavailable";
  readonly label: string;
  readonly detail: string;
}

const ecommerceIds = new Set([
  "happy-path",
  "business-failure",
  "lost-response",
  "compensation-failure",
]);
const orderConcernIds = new Set([
  "happy-path",
  "already-in-transit",
  "lost-response",
  "compensation-failure",
]);

export function supportsScenario(entry: ScenarioIndexEntry): boolean {
  if (entry.presentation === "ecommerce") return ecommerceIds.has(entry.id);
  if (entry.presentation === "order-concern") return orderConcernIds.has(entry.id);
  return false;
}

export function assessScenario(entry: ScenarioIndexEntry, trace: RunTrace): ScenarioAssessment {
  const proof = evaluateProof(trace.events, trace.proofs, trace.outcome, true);
  const recovery = evaluateRecovery(trace.events, trace.outcome, true);
  const verified = terminalVerified(trace.outcome, proof.terminalVerified, recovery);
  if (!supportsScenario(entry)) {
    return {
      state: "unavailable",
      label: verified ? "Verified" : "No assessment",
      detail: "No expected scenario result is defined for this recording.",
    };
  }
  if (trace.outcome === "running" || trace.outcome === "compensating") {
    return {
      state: "pending",
      label: "Pending",
      detail: "The recorded scenario has not finished.",
    };
  }
  if (entry.id === "compensation-failure" && trace.outcome === "human_required") {
    return assessSafeStop(trace, entry);
  }
  const expected =
    entry.id === "happy-path" || entry.id === "lost-response"
      ? "succeeded_verified"
      : "compensated_verified";
  if (trace.outcome !== expected) {
    return failed(`Expected ${expected}; the recording ends as ${trace.outcome}.`);
  }
  if (!verified) return failed(missingEvidence(expected));
  const chargeTool =
    entry.presentation === "order-concern" ? "issue_shipping_credit" : "charge_payment";
  const refundTool =
    entry.presentation === "order-concern" ? "reverse_shipping_credit" : "refund_payment";
  if (entry.id === "lost-response" && !hasReconciledPayment(trace.events, chargeTool)) {
    return failed("No provider evidence confirms the payment after its reply was lost.");
  }
  if (
    entry.id === "compensation-failure" &&
    !hasResolvedRefund(trace.events, chargeTool, refundTool)
  ) {
    return failed(
      "The uncertain refund has no matching human resolution before recovery completed.",
    );
  }
  return {
    state: "passed",
    label: "Passed",
    detail: passedDetail(entry.id),
  };
}

function missingEvidence(expected: string): string {
  return expected === "compensated_verified"
    ? "The recovery lacks a confirmed compensation outcome for every undone change."
    : "The expected outcome has no complete terminal proof.";
}

function passedDetail(id: string): string {
  if (id === "lost-response") return "Payment reconciled; order completed and verified.";
  if (id === "compensation-failure")
    return "Human review resolved the refund; every undo has a confirmed outcome.";
  if (id === "business-failure" || id === "already-in-transit")
    return "All earlier changes undone; each undo has a receipt.";
  return "Order completed and verified.";
}

function failed(detail: string): ScenarioAssessment {
  return { state: "failed", label: "Not passed", detail };
}

function hasReconciledPayment(
  events: readonly TraceEvent[],
  chargeTool = "charge_payment",
): boolean {
  const unknownPayments = new Set<string>();
  for (const event of events) {
    if (event.tool_name !== chargeTool || event.direction !== "forward") continue;
    if (
      event.operation_id !== null &&
      event.event_type === "effect_outcome_recorded" &&
      event.redacted_output?.kind === "outcome_unknown"
    )
      unknownPayments.add(event.operation_id);
    if (
      event.event_type === "reconciliation_recorded" &&
      event.redacted_output?.kind === "reconcile_effect_confirmed" &&
      event.receipt !== null &&
      event.operation_id !== null &&
      unknownPayments.has(event.operation_id)
    )
      return true;
  }
  return false;
}

function uncertainRefund(
  events: readonly TraceEvent[],
  chargeTool = "charge_payment",
  refundTool = "refund_payment",
): TraceEvent | undefined {
  const confirmedCharges = new Set<string>();
  for (const event of events) {
    if (
      event.tool_name === chargeTool &&
      event.direction === "forward" &&
      event.operation_id !== null &&
      event.redacted_output?.kind === "effect_confirmed" &&
      event.receipt !== null
    )
      confirmedCharges.add(event.operation_id);
    if (
      event.event_type === "compensation_outcome_recorded" &&
      event.direction === "compensation" &&
      event.tool_name === refundTool &&
      event.operation_id !== null &&
      event.redacted_output?.kind === "outcome_unknown" &&
      event.compensates_operation_id !== null &&
      confirmedCharges.has(event.compensates_operation_id)
    )
      return event;
  }
  return undefined;
}

function refundPause(events: readonly TraceEvent[], refund: TraceEvent): TraceEvent | undefined {
  return events.find(
    (event) =>
      event.saga_seq > refund.saga_seq &&
      event.event_type === "human_required" &&
      event.authority === "workflow" &&
      event.before_status === "compensating" &&
      event.after_status === "human_required",
  );
}

function assessSafeStop(trace: RunTrace, entry?: ScenarioIndexEntry): ScenarioAssessment {
  const chargeTool =
    entry?.presentation === "order-concern" ? "issue_shipping_credit" : "charge_payment";
  const refundTool =
    entry?.presentation === "order-concern" ? "reverse_shipping_credit" : "refund_payment";
  const refund = uncertainRefund(trace.events, chargeTool, refundTool);
  const pause = refund && refundPause(trace.events, refund);
  const stopped =
    refund &&
    pause &&
    trace.finished_at === null &&
    trace.events.at(-1)?.event_id === pause.event_id &&
    onlyAskedAbout(refund, pause, trace.events);
  if (!stopped) return failed("No safe pause is recorded immediately after the uncertain refund.");
  return {
    state: "passed",
    label: "Safety check passed",
    detail: "Safe stop demonstrated — human review remains required.",
  };
}

function hasResolvedRefund(
  events: readonly TraceEvent[],
  chargeTool = "charge_payment",
  refundTool = "refund_payment",
): boolean {
  const refund = uncertainRefund(events, chargeTool, refundTool);
  const pause = refund && refundPause(events, refund);
  if (!refund || !pause) return false;
  const resolution = events.find(
    (event) =>
      event.saga_seq > pause.saga_seq &&
      event.event_type === "human_resolved" &&
      event.authority === "human" &&
      event.operation_id === refund.operation_id &&
      event.before_status === "human_required" &&
      event.after_status === "compensating",
  );
  const terminal = events.findLast((event) => event.event_type === "terminal_assigned");
  if (!resolution || !terminal || resolution.saga_seq >= terminal.saga_seq) return false;
  return onlyAskedAbout(refund, resolution, events);
}

/** While a refund is unclear, asking about it is fine. Sending anything is not. */
function onlyAskedAbout(
  refund: TraceEvent,
  until: TraceEvent,
  events: readonly TraceEvent[],
): boolean {
  return events
    .filter(({ saga_seq }) => saga_seq > refund.saga_seq && saga_seq < until.saga_seq)
    .every(
      (event) =>
        event.direction === null ||
        (event.event_type === "reconciliation_recorded" &&
          event.operation_id === refund.operation_id),
    );
}
