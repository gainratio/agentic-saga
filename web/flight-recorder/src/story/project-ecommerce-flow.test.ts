import { describe, expect, it } from "vitest";
import { projectReplay } from "../replay/project-replay";
import { loadTraceFixture, type TraceFixtureName } from "../test/load-trace-fixture";
import { parseRunTrace } from "../trace/parse-run-trace";
import type { RunTrace, TraceEvent } from "../trace/schema";
import { projectEcommerceFlow, projectOrderConcernFlow } from "./project-ecommerce-flow";

function flow(name: TraceFixtureName, cursor = 999) {
  const parsed = parseRunTrace(loadTraceFixture(name));
  if (!parsed.ok) throw new Error("fixture must be valid");
  return projectEcommerceFlow(projectReplay(parsed.trace, cursor));
}

function trace(name: TraceFixtureName): RunTrace {
  const parsed = parseRunTrace(loadTraceFixture(name));
  if (!parsed.ok) throw new Error("fixture must be valid");
  return parsed.trace;
}

function resolvedCompensation(): RunTrace {
  const paused = trace("compensation-failure");
  const recovered = trace("business-failure");
  const refund = paused.events.findLast((event) => event.tool_name === "refund_payment");
  const pause = paused.events.at(-1);
  if (!refund || !pause) throw new Error("fixture must include refund and pause evidence");
  const resolution: TraceEvent = {
    ...pause,
    event_id: "evt_humanresolution0123456789",
    event_type: "human_resolved",
    saga_seq: pause.saga_seq + 1,
    authority: "human",
    before_status: "human_required",
    after_status: "compensating",
    operation_id: refund.operation_id,
  };
  const compensated = ["schedule_fulfillment", "charge_payment", "reserve_inventory"].map((tool) =>
    paused.events.find(
      (event) => event.tool_name === tool && event.event_type === "effect_outcome_recorded",
    ),
  );
  if (compensated.some((event) => !event?.operation_id)) {
    throw new Error("fixture must include confirmed forward effects");
  }
  const compensatedIds = compensated.map((event) => String(event?.operation_id));
  const suffix = recovered.events.slice(-3).map((event, index) => ({
    ...event,
    trace_id: paused.run_id,
    saga_seq: resolution.saga_seq + index + 1,
    compensates_operation_id:
      event.tool_name === "release_inventory"
        ? String(
            paused.events.find(
              (candidate) =>
                candidate.tool_name === "reserve_inventory" &&
                candidate.event_type === "effect_outcome_recorded",
            )?.operation_id,
          )
        : event.compensates_operation_id,
    rationale:
      event.event_type === "compensation_completed"
        ? { ...event.rationale, compensated_operation_ids: compensatedIds }
        : event.rationale,
  }));
  return {
    ...paused,
    outcome: "compensated_verified",
    finished_at: recovered.finished_at,
    events: [...paused.events, resolution, ...suffix],
  };
}

const ORDER_CONCERN_TOOLS: Readonly<Record<string, string>> = {
  reserve_inventory: "reserve_replacement",
  charge_payment: "issue_shipping_credit",
  schedule_fulfillment: "book_express_courier",
  verify_order: "verify_original_stopped",
  cancel_fulfillment: "cancel_express_courier",
  refund_payment: "reverse_shipping_credit",
  release_inventory: "release_replacement",
};

function cursorFor(name: TraceFixtureName, eventType: string, toolName?: string): number {
  const parsed = parseRunTrace(loadTraceFixture(name));
  if (!parsed.ok) throw new Error("fixture must be valid");
  const cursor = parsed.trace.events.findIndex(
    ({ event_type, tool_name }) =>
      event_type === eventType && (!toolName || tool_name === toolName),
  );
  if (cursor < 0) throw new Error(`fixture must include ${eventType}`);
  return cursor;
}

describe("projectEcommerceFlow", () => {
  it("explains a verified happy path with no invented rollback", () => {
    const result = flow("happy-path");

    expect(result.headline).toBe("Order completed safely");
    expect(result.phase).toBe("succeeded");
    expect(result.forward.map(({ state }) => state)).toEqual([
      "complete",
      "complete",
      "complete",
      "complete",
    ]);
    expect(result.rollback.map(({ state }) => state)).toEqual(["waiting", "waiting", "waiting"]);
  });

  it("shows verified effects being undone in reverse order", () => {
    const result = flow("business-failure");

    expect(result.headline).toBe("Every completed change was safely undone");
    expect(result.phase).toBe("compensated");
    expect(result.forward.map(({ state }) => state)).toEqual([
      "reversed",
      "reversed",
      "reversed",
      "failed",
    ]);
    expect(result.rollback.map(({ id, state }) => [id, state])).toEqual([
      ["cancel-fulfillment", "complete"],
      ["refund-payment", "complete"],
      ["release-inventory", "complete"],
    ]);
  });

  it("makes a lost response visibly uncertain until reconciliation proves the charge", () => {
    const uncertain = flow(
      "lost-response",
      cursorFor("lost-response", "effect_outcome_recorded", "charge_payment"),
    );
    const reconciled = flow("lost-response", cursorFor("lost-response", "reconciliation_recorded"));

    expect(uncertain.forward.find(({ id }) => id === "charge-payment")?.state).toBe("checking");
    expect(uncertain.headline).toBe("Checking what the payment provider actually did");
    expect(reconciled.forward.find(({ id }) => id === "charge-payment")?.state).toBe("complete");
    expect(reconciled.headline).toBe("Provider evidence confirms the payment completed");
  });

  it("stops at the uncertain refund and asks a human instead of guessing", () => {
    const result = flow("compensation-failure");

    expect(result.headline).toBe("Paused safely for human review");
    expect(result.phase).toBe("human");
    expect(result.rollback.map(({ state }) => state)).toEqual(["complete", "attention", "waiting"]);
  });

  it("asks a human about a step that nobody can confirm, too", () => {
    const lost = trace("lost-response");
    const unknown = lost.events.slice(0, 5);
    const last = unknown.at(-1);
    if (!last) throw new Error("fixture must include a lost reply");
    const pause: TraceEvent = {
      ...last,
      event_type: "human_required",
      saga_seq: last.saga_seq + 1,
      after_status: "human_required",
      redacted_output: null,
    };

    const result = projectEcommerceFlow(
      projectReplay({ ...lost, outcome: "human_required", events: [...unknown, pause] }, 5),
    );

    expect(result.forward.find(({ id }) => id === "charge-payment")?.state).toBe("attention");
  });

  it("does not claim a confirmed payment while the refund is unclear", () => {
    const cursor = cursorFor("compensation-failure", "reconciliation_recorded");

    expect(flow("compensation-failure", cursor).headline).toBe(
      "Checking what the payment provider actually did",
    );
  });

  it("upgrades an unresolved undo step after the matching human resolution", () => {
    const resolved = resolvedCompensation();
    const result = projectEcommerceFlow(projectReplay(resolved, resolved.events.length - 1));

    expect(result.headline).toBe("Every completed change was safely undone");
    expect(result.phase).toBe("compensated");
    expect(result.rollback.map(({ id, state }) => [id, state])).toEqual([
      ["cancel-fulfillment", "complete"],
      ["refund-payment", "complete"],
      ["release-inventory", "complete"],
    ]);
  });

  it("agrees with the order-concern header after a human resolves the credit removal", () => {
    const resolved = resolvedCompensation();
    const mapped: RunTrace = {
      ...resolved,
      events: resolved.events.map((event) => ({
        ...event,
        tool_name: event.tool_name
          ? (ORDER_CONCERN_TOOLS[event.tool_name] ?? event.tool_name)
          : null,
      })),
    };
    const result = projectOrderConcernFlow(projectReplay(mapped, mapped.events.length - 1));

    expect(result.headline).toBe("Every completed change was safely undone");
    expect(result.rollback.map(({ id, state }) => [id, state])).toEqual([
      ["cancel-express-courier", "complete"],
      ["reverse-shipping-credit", "complete"],
      ["release-replacement", "complete"],
    ]);
  });

  it("distinguishes provider checking from recorded human review for any compensation", () => {
    const parsed = parseRunTrace(loadTraceFixture("compensation-failure"));
    if (!parsed.ok) throw new Error("fixture must be valid");
    const trace = {
      ...parsed.trace,
      events: parsed.trace.events.map((event) => ({
        ...event,
        tool_name: event.tool_name === "refund_payment" ? "release_inventory" : event.tool_name,
      })),
    };
    const uncertainCursor = trace.events.findIndex(
      (event) =>
        event.tool_name === "release_inventory" &&
        event.event_type === "compensation_outcome_recorded",
    );
    const checking = projectEcommerceFlow(projectReplay(trace, uncertainCursor));
    const human = projectEcommerceFlow(projectReplay(trace, trace.events.length - 1));

    expect(checking.rollback.find(({ id }) => id === "release-inventory")?.state).toBe("checking");
    expect(human.rollback.find(({ id }) => id === "release-inventory")?.state).toBe("attention");
    expect(human.detail).toContain("recovery result");
  });

  it("shows only evidence visible at the current replay position", () => {
    const result = flow("business-failure", 0);

    expect(result.headline).toBe("The agent is reading the order goal");
    expect(result.forward.every(({ state }) => state === "waiting")).toBe(true);
    expect(result.rollback.every(({ state }) => state === "waiting")).toBe(true);
  });
});
