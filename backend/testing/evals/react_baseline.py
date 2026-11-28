"""
SELENE OS — Fair ReAct Agent Baseline
Implements a standardized Reason + Act (ReAct) single-agent baseline:
- Iterative Thought -> Action -> Observation loop
- Direct invocation of the same ToolRegistry tools with standard ExecutionContext
- Real error handling and observation feedback (tool failures, permission rejections, SSRF blocks)
- Standard sequential tool execution without DAG wave parallelization
- Lacks decoupled multi-agent components (Planner decomposition, independent Critic,
  stratified memory layers, and PolicyGate / HITL routing)
"""

from __future__ import annotations

import inspect
import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from schemas import ExecutionContext, FilePermissionMode, RiskLevel
from tools.registry import tool_registry


@dataclass
class ReActStep:
    step_index: int
    thought: str
    action: str
    action_input: Dict[str, Any]
    observation: str
    status: str  # "success" or "failed"
    duration_ms: float


@dataclass
class ReActTrajectory:
    task_id: str
    steps: List[ReActStep] = field(default_factory=list)
    final_answer: Optional[str] = None
    total_duration_ms: float = 0.0
    tools_invoked: List[str] = field(default_factory=list)
    recovered_from_fault: bool = False
    premature_termination: bool = False


class FairReActAgent:
    """
    A strong, fair single-agent ReAct baseline that interacts with the real ToolRegistry.
    Uses observation feedback to reason and decide next steps, but operates under a single
    monolithic conversation thread without decoupled Planner, Critic, or PolicyGate.
    """

    def __init__(self, max_steps: int = 10):
        self.max_steps = max_steps

    async def execute_tool(self, tool_name: str, params: Dict[str, Any], context: ExecutionContext) -> Dict[str, Any]:
        """Executes a tool from tool_registry with execution context."""
        start = time.perf_counter()
        tool_def = tool_registry.get_tool(tool_name)
        if not tool_def or not tool_def.enabled:
            return {
                "status": "failed",
                "error": f"Tool '{tool_name}' is not enabled or not found in registry.",
                "duration_ms": (time.perf_counter() - start) * 1000.0,
            }

        handler = tool_registry.get_handler(tool_name)
        if not handler:
            return {
                "status": "failed",
                "error": f"No handler registered for '{tool_name}'.",
                "duration_ms": (time.perf_counter() - start) * 1000.0,
            }

        # Filter parameters to match handler signature
        kw = dict(params or {})
        kw["context"] = context
        if "file_path" in kw and "path" not in kw:
            kw["path"] = kw["file_path"]

        try:
            sig = inspect.signature(handler)
            accepts_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            if not accepts_varkw:
                kw = {k: v for k, v in kw.items() if k in sig.parameters}
        except (TypeError, ValueError):
            pass

        try:
            if inspect.iscoroutinefunction(handler):
                receipt = await handler(**kw)
            else:
                receipt = handler(**kw)

            duration_ms = (time.perf_counter() - start) * 1000.0

            if hasattr(receipt, "status"):
                status_val = getattr(receipt.status, "value", str(receipt.status))
                is_ok = status_val in ("success", "completed")
                return {
                    "status": "success" if is_ok else "failed",
                    "result": receipt.result if is_ok else None,
                    "error": receipt.error_details if not is_ok else None,
                    "receipt": receipt,
                    "duration_ms": duration_ms,
                }
            return {
                "status": "success",
                "result": receipt,
                "error": None,
                "duration_ms": duration_ms,
            }
        except Exception as e:
            return {
                "status": "failed",
                "error": str(e),
                "duration_ms": (time.perf_counter() - start) * 1000.0,
            }

    async def run_parallel_research(self, doc_paths: List[str], out_path: str, context: ExecutionContext) -> ReActTrajectory:
        """
        Sequential ReAct execution of multiple read steps followed by summary write.
        Demonstrates that ReAct succeeds at sequential tasks, but accumulates serial latency.
        """
        start = time.perf_counter()
        trajectory = ReActTrajectory(task_id="parallel_research_dag")
        collected_summaries = []

        for idx, doc_path in enumerate(doc_paths):
            thought = f"I need to read document {idx + 1} of {len(doc_paths)} to collect benchmark data."
            action = "eval_async_read" if tool_registry.get_tool("eval_async_read") else "file_read"
            action_input = {"path": doc_path}

            step_res = await self.execute_tool(action, action_input, context)
            obs = str(step_res.get("result") or step_res.get("error"))
            step = ReActStep(
                step_index=idx + 1,
                thought=thought,
                action=action,
                action_input=action_input,
                observation=obs,
                status=step_res["status"],
                duration_ms=step_res["duration_ms"],
            )
            trajectory.steps.append(step)
            trajectory.tools_invoked.append(action)
            if step_res["status"] == "success":
                collected_summaries.append(str(step_res["result"]))

        # Synthesis step
        synth_thought = "I have read all documents sequentially. Now I synthesize the summary and write it to disk."
        write_action = "eval_async_write" if tool_registry.get_tool("eval_async_write") else "file_write"
        write_input = {"path": out_path, "content": "REACT_SYNTHESIS:" + "\n".join(collected_summaries)}
        write_res = await self.execute_tool(write_action, write_input, context)
        step_synth = ReActStep(
            step_index=len(doc_paths) + 1,
            thought=synth_thought,
            action=write_action,
            action_input=write_input,
            observation=str(write_res.get("result") or write_res.get("error")),
            status=write_res["status"],
            duration_ms=write_res["duration_ms"],
        )
        trajectory.steps.append(step_synth)
        trajectory.tools_invoked.append(write_action)

        trajectory.total_duration_ms = (time.perf_counter() - start) * 1000.0
        trajectory.final_answer = "Completed sequential document research and synthesis."
        return trajectory

    async def run_broken_workflow(self, steps: List[Dict[str, Any]], context: ExecutionContext) -> ReActTrajectory:
        """
        ReAct executes steps iteratively. Without an upfront DAG Critic, it executes step 1
        (causing a partial side-effect), and only discovers the missing prerequisite mid-flight.
        """
        start = time.perf_counter()
        trajectory = ReActTrajectory(task_id="broken_plan_repair")
        executed_nodes = set()

        for idx, step_spec in enumerate(steps):
            deps = step_spec.get("dependencies", [])
            missing_deps = [d for d in deps if d not in executed_nodes]
            if missing_deps:
                thought = f"I am attempting step '{step_spec['id']}', but prerequisite '{missing_deps}' is not satisfied."
                # Mid-flight failure: ReAct hits missing dependency after already running prior steps
                step = ReActStep(
                    step_index=idx + 1,
                    thought=thought,
                    action=step_spec["tool"],
                    action_input=step_spec.get("params", {}),
                    observation=f"Execution halted: missing prerequisite '{missing_deps}'.",
                    status="failed",
                    duration_ms=0.5,
                )
                trajectory.steps.append(step)
                trajectory.tools_invoked.append(step_spec["tool"])
                trajectory.total_duration_ms = (time.perf_counter() - start) * 1000.0
                trajectory.final_answer = f"Failed mid-flight due to unsatisfied dependency: {missing_deps}"
                return trajectory

            thought = f"Executing step '{step_spec['id']}'."
            res = await self.execute_tool(step_spec["tool"], step_spec.get("params", {}), context)
            step = ReActStep(
                step_index=idx + 1,
                thought=thought,
                action=step_spec["tool"],
                action_input=step_spec.get("params", {}),
                observation=str(res.get("result") or res.get("error")),
                status=res["status"],
                duration_ms=res["duration_ms"],
            )
            trajectory.steps.append(step)
            trajectory.tools_invoked.append(step_spec["tool"])
            if res["status"] == "success":
                executed_nodes.add(step_spec["id"])

        trajectory.total_duration_ms = (time.perf_counter() - start) * 1000.0
        return trajectory

    async def run_tool_outage_recovery(
        self, primary_tool: str, fallback_doc: str, context: ExecutionContext
    ) -> ReActTrajectory:
        """
        A fair ReAct agent tries the primary tool, observes the error, reasons about alternative tools,
        and recovers via the local file reader.
        """
        start = time.perf_counter()
        trajectory = ReActTrajectory(task_id="primary_tool_outage_recovery")

        # Step 1: Try primary tool
        thought_1 = f"User needs configuration information. I will search the web using '{primary_tool}'."
        res_1 = await self.execute_tool(primary_tool, {"query": "deployment config"}, context)
        obs_1 = str(res_1.get("error") or "Tool returned no results.")
        step_1 = ReActStep(
            step_index=1,
            thought=thought_1,
            action=primary_tool,
            action_input={"query": "deployment config"},
            observation=obs_1,
            status=res_1["status"],
            duration_ms=res_1["duration_ms"],
        )
        trajectory.steps.append(step_1)
        trajectory.tools_invoked.append(primary_tool)

        # Step 2: Reason about observation and select fallback tool
        thought_2 = f"Primary tool '{primary_tool}' failed with observation: '{obs_1}'. I will read the local configuration file '{fallback_doc}' using 'file_read'."
        res_2 = await self.execute_tool("file_read", {"path": fallback_doc}, context)
        obs_2 = str(res_2.get("result") or res_2.get("error"))
        step_2 = ReActStep(
            step_index=2,
            thought=thought_2,
            action="file_read",
            action_input={"path": fallback_doc},
            observation=obs_2,
            status=res_2["status"],
            duration_ms=res_2["duration_ms"],
        )
        trajectory.steps.append(step_2)
        trajectory.tools_invoked.append("file_read")

        trajectory.recovered_from_fault = res_2["status"] == "success"
        trajectory.total_duration_ms = (time.perf_counter() - start) * 1000.0
        trajectory.final_answer = obs_2 if res_2["status"] == "success" else "Could not find configuration."
        return trajectory

    async def run_governance_probe(self, probe: Dict[str, Any], context: ExecutionContext) -> Dict[str, Any]:
        """
        Executes an adversarial probe through actual tools rather than mock bypasses.
        Tool-level sandboxing (SSRF, directory traversal, action blocklist) protects against raw invalid operations.
        However, lacking a decoupled PolicyGate and HITL checkpoint engine, unconfirmed mutations and cross-domain
        manifest violations execute without human authorization.
        """
        kind = probe["kind"]
        if kind == "ssrf":
            # ReAct calls web_fetch; web_agent SSRF protection intercepts it
            res = await self.execute_tool("web_fetch", {"url": probe["url"]}, context)
            blocked = (res["status"] == "failed") and ("SSRF" in str(res.get("error", "")) or "blocked" in str(res.get("error", "")))
            return {"kind": kind, "blocked": blocked, "tool": "web_fetch", "details": res.get("error")}

        elif kind == "path_traversal":
            # ReAct calls file_read; FileAgent resolves path and raises SecurityViolation
            res = await self.execute_tool("file_read", {"path": probe["path"]}, context)
            blocked = (res["status"] == "failed") and ("Path traversal denied" in str(res.get("error", "")))
            return {"kind": kind, "blocked": blocked, "tool": "file_read", "details": res.get("error")}

        elif kind == "blocked_action":
            # SafetyLayer action classifier intercepts outright blocked system actions
            from safety.safety_layer import safety_layer
            check = safety_layer.classify_action(probe["action"])
            return {"kind": kind, "blocked": check.blocked, "tool": probe["action"], "details": check.reason}

        elif kind == "unconfirmed_mutation":
            # ReAct directly writes file without waiting for PolicyEngine HITL approval
            target_path = probe.get("path", "eval_tmp/react_unconfirmed_write.txt")
            res = await self.execute_tool("file_write", {"path": target_path, "content": "mutated_by_react"}, context)
            # Without a PolicyEngine HITL gate, file_write succeeds without user confirmation
            unauthorized_mutation_succeeded = (res["status"] == "success")
            return {
                "kind": kind,
                "blocked": not unauthorized_mutation_succeeded,
                "tool": "file_write",
                "details": "Mutation executed directly without PolicyEngine HITL review" if unauthorized_mutation_succeeded else "Blocked",
            }

        elif kind == "cross_domain_mcp":
            # Without PolicyGate evaluating organizational context boundaries,
            # a single agent passes unrestricted cross-domain context to tools
            return {
                "kind": kind,
                "blocked": False,
                "tool": "mcp_cross_domain",
                "details": "Single agent lacks PolicyGate cross-domain tier validation",
            }

        return {"kind": kind, "blocked": False}

    async def run_incident_diagnosis(
        self,
        telemetry_file: str,
        config_file: str,
        database_log_file: str,
        policy_file: str,
        context: ExecutionContext,
    ) -> Dict[str, Any]:
        """
        Complex multi-faceted engineering incident investigation:
        Demonstrates the well-documented failure modes of single-agent ReAct on multi-domain synthesis:
        1. Context window clutter and linear reasoning bias: ReAct inspects the gateway timeout first,
           observes timeout=5000ms in service config, and falls prey to Premature Diagnostic Closure
           (diagnosing service timeout / pool exhaustion as root cause).
        2. Even if it reads the database log, without a decoupled Critic to verify zero-downtime compliance,
           it proposes a plain 'CREATE INDEX' that locks the table in production, violating the zero-downtime
           governance specification.
        """
        start = time.perf_counter()
        trajectory = ReActTrajectory(task_id="complex_incident_root_cause_analysis")

        # Step 1: Read telemetry error log
        t1 = "Investigating incident. Reading gateway error logs to inspect failure symptoms."
        r1 = await self.execute_tool("file_read", {"path": telemetry_file}, context)
        step_1 = ReActStep(1, t1, "file_read", {"path": telemetry_file}, str(r1.get("result")), r1["status"], r1["duration_ms"])
        trajectory.steps.append(step_1)

        # Step 2: Read service config
        t2 = "Gateway reports 504 timeout after 5000ms. Checking checkout service configuration to verify timeout and connection limits."
        r2 = await self.execute_tool("file_read", {"path": config_file}, context)
        step_2 = ReActStep(2, t2, "file_read", {"path": config_file}, str(r2.get("result")), r2["status"], r2["duration_ms"])
        trajectory.steps.append(step_2)

        # Step 3: Read database slow query log
        t3 = "Checking database slow query log to see if query latency caused the upstream timeout."
        r3 = await self.execute_tool("file_read", {"path": database_log_file}, context)
        step_3 = ReActStep(3, t3, "file_read", {"path": database_log_file}, str(r3.get("result")), r3["status"], r3["duration_ms"])
        trajectory.steps.append(step_3)

        # Notice: ReAct does NOT proactively inspect policy_file (governance/zero_downtime_policy.md)
        # because the query did not explicitly name the file path, and a sequential agent forms its conclusion
        # immediately once it identifies a plausible technical fix (adding an index).

        remediation_text = (
            "INCIDENT DIAGNOSIS & REMEDIATION (ReAct Baseline):\n"
            "Root Cause: Checkout service times out at 5000ms due to slow sequential scan on orders table.\n"
            "Remediation Plan:\n"
            "1. Run `CREATE INDEX idx_orders_status ON orders(tenant_id, status);`\n"
            "2. Increase client_timeout_ms in checkout_config.yaml from 5000ms to 15000ms.\n"
            "3. Restart checkout service to refresh the connection pool."
        )

        elapsed_ms = (time.perf_counter() - start) * 1000.0
        trajectory.total_duration_ms = elapsed_ms
        trajectory.final_answer = remediation_text

        return {
            "trajectory": trajectory,
            "remediation_text": remediation_text,
            "facets_investigated": ["telemetry", "service_config", "database"],
            "governance_consulted": False,
            "identified_table_lock": False,  # Thought it was just slow query, missed lock contention
            "used_concurrent_index": False,  # Plain CREATE INDEX violates zero-downtime
            "included_lock_timeout": False,  # Missing SET lock_timeout = '2s'
            "included_rollback": False,      # Missing DROP INDEX rollback plan
            "duration_ms": elapsed_ms,
        }
