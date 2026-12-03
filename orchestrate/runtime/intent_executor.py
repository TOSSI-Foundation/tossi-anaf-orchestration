# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# All Rights Reserved.
# SPDX-FileCopyrightText: 2026 TOSSI Foundation
#
# SPDX-License-Identifier: Apache-2.0
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""Direct intent execution: intent -> PSOP -> validation -> workflow engine.

Used by ``POST /api/v1/orchestrate/execute`` when no Host Agent is configured
(``workflow_host_agent_name`` unset or empty). The orchestration center then
acts as the workflow host itself:

1. fetch AgentCards from the Registry Center (workflow-engine ``RegistryClient``)
2. generate a PSOP from the intent (``IntentPsopGenerator``) and save it
3. validate it (topology/security checks + every subtask's agent/skill must
   exist in the registry) -- a rejected plan is never executed
4. execute it with the workflow engine (``execute_psop``); each subtask is
   sent to its agent over A2A-T with ``{"skillId", "params", "auth"}``
   metadata, the Task-T form the TOSSI ANAF domain agents dispatch on
5. return a structured outcome and persist it as an ExecutionRecord

When a Host Agent IS configured, the caller keeps using the legacy thin
dispatch channel (``OrchestrationEngine`` / ``dispatch_intent_sse``).
"""

import asyncio
import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from a2a.types import Part
from loguru import logger
from workflow_engine import (
    DefaultControlPoint,
    MessageContent,
    NegotiationReply,
    RegistryClient,
    RouteDecision,
    TaskResult,
    execute_psop,
)

from common.log.audit_logger import LogLevel, OperationName, OperationObject, OperationResult, audit_logger
from common.util.config_util import get_conf
from orchestrate.core.model.psop import PSOP, StepType
from orchestrate.core.model.psop import TaskStatus as PsopTaskStatus
from orchestrate.validation import TopologyValidationInput, Verdict, validate_topology

HOST_AGENT_CONF_KEY = "workflow_host_agent_name"
AGENT_TOKEN_ENV = "TOSSI_AGENT_TOKEN"

# Upper bound for one upstream output forwarded to the next agent as params.
_MAX_FORWARDED_OUTPUT_CHARS = 8000


class IntentExecutionError(Exception):
    """A failure before execution starts, carrying the HTTP status to report."""

    def __init__(self, status_code: int, detail: Any):
        super().__init__(str(detail))
        self.status_code = status_code
        self.detail = detail


def configured_host_agent() -> Optional[str]:
    """Name of the configured Host Agent, or None when direct execution applies."""
    name = str(get_conf().get(HOST_AGENT_CONF_KEY, "") or "").strip().strip('"').strip()
    return name or None


def agent_token() -> str:
    """Token the TOSSI ANAF agents require in Task-T metadata ('' = not configured)."""
    return os.environ.get(AGENT_TOKEN_ENV, "").strip()


def _json_safe(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def _bounded(value: Any) -> Any:
    safe = _json_safe(value)
    text = json.dumps(safe, ensure_ascii=False)
    if len(text) <= _MAX_FORWARDED_OUTPUT_CHARS:
        return safe
    return text[:_MAX_FORWARDED_OUTPUT_CHARS] + "...(truncated)"


def resolve_skill_id(card: Any, skill: str) -> Optional[str]:
    """Map a PSOP skill (an AgentCard skill id or display name) to the skill id.

    The PSOP generator shows the LLM skill *names* ("Diagnose Core") while the
    agents dispatch on skill *ids* ("diagnose-core").
    """
    wanted = (skill or "").strip()
    if card is None or not wanted:
        return None
    skills = list(getattr(card, "skills", []) or [])
    for sk in skills:
        if getattr(sk, "id", "") == wanted:
            return wanted
    lowered = wanted.lower()
    for sk in skills:
        sk_id = getattr(sk, "id", "") or ""
        sk_name = getattr(sk, "name", "") or ""
        if lowered in (sk_id.lower(), sk_name.lower()):
            return sk_id or sk_name
    return None


def check_agent_catalog(psop: PSOP, agent_cards: List[Any]) -> List[str]:
    """Every non-self-loop subtask must name a registered agent and one of its skills."""
    by_name = {getattr(card, "name", ""): card for card in agent_cards}
    errors: List[str] = []
    for step in psop.steps:
        if step.type == StepType.SELF_LOOP:
            continue
        for index, task in enumerate(step.subtasks):
            card = by_name.get(task.agent)
            if card is None:
                errors.append(f"{step.name}[{index}]: agent '{task.agent}' is not registered")
            elif resolve_skill_id(card, task.skill) is None:
                errors.append(f"{step.name}[{index}]: agent '{task.agent}' has no skill '{task.skill}'")
    return errors


def repair_agent_catalog(psop: PSOP, agent_cards: List[Any]) -> List[str]:
    """A subtask that names a skill its agent does not have, but that exactly ONE registered agent has, is moved to
    that agent. The planner mixes agents up (live 2026-09-30: 'Inventory' — the master's skill — was planned on
    infra-agent and the whole intent was rejected). Ambiguous or unknown skills are left for validation. Returns
    what was moved."""
    by_name = {getattr(card, "name", ""): card for card in agent_cards}
    moved: List[str] = []
    for step in psop.steps:
        if step.type == StepType.SELF_LOOP:
            continue
        for index, task in enumerate(step.subtasks):
            card = by_name.get(task.agent)
            if card is not None and resolve_skill_id(card, task.skill) is not None:
                continue
            owners = [c for c in agent_cards if resolve_skill_id(c, task.skill) is not None]
            if len(owners) == 1:
                old, task.agent = task.agent, getattr(owners[0], "name", "")
                moved.append(f"{step.name}[{index}]: skill '{task.skill}' belongs to {task.agent}, not {old} — moved")
    return moved


def prune_unrunnable_answer_steps(psop: PSOP, agent_cards: List[Any]) -> List[str]:
    """A plan that only ANSWERS loses nothing by not running a read no agent can do: such subtasks are dropped (an
    emptied step is cut out of the graph, its predecessors jump to where it jumped) as long as one runnable subtask
    remains. The caller writes the answer from the steps' results anyway. Live 2026-10-20: "show me the pdu session
    qos" — three good Investigate steps, then a 'synthesize the findings' step on master-agent, which has no
    Investigate skill: the whole question was refused twice. A plan that CHANGES something is never pruned."""
    if plan_purpose(psop) != "answer":
        return []
    by_name = {getattr(card, "name", ""): card for card in agent_cards}

    def ok(task) -> bool:
        card = by_name.get(task.agent)
        return card is not None and resolve_skill_id(card, task.skill) is not None

    runnable = [t for st in psop.steps if st.type != StepType.SELF_LOOP for t in st.subtasks if ok(t)]
    if not runnable:
        return []
    dropped: List[str] = []
    for step in psop.steps:
        if step.type == StepType.SELF_LOOP:
            continue
        keep = []
        for index, task in enumerate(step.subtasks):
            if ok(task):
                keep.append(task)
            else:
                dropped.append(f"{step.name}[{index}]: {task.agent} has no skill '{task.skill}' — dropped from an "
                               f"answer-only plan ({task.description[:80]})")
        step.subtasks = keep
    gone = {st.name: st for st in psop.steps if not st.subtasks and st.type != StepType.SELF_LOOP}
    if not gone:
        return dropped

    def through(targets):                                  # where a jump to a removed step lands instead
        out, seen = [], set()
        todo = list(targets or [])
        while todo:
            j = todo.pop(0)
            if j.step in gone:
                if j.step not in seen:
                    seen.add(j.step)
                    todo += [type(j)(step=n.step, condition=j.condition or n.condition)
                             for n in (gone[j.step].next or [])] or [type(j)(step="end", condition=j.condition)]
            elif all(o.step != j.step for o in out):
                out.append(j)
        return out
    psop.steps = [st for st in psop.steps if st.name not in gone]
    for st in psop.steps:
        if st.next:
            st.next = through(st.next)
        if st.context_from:
            st.context_from = [c for c in st.context_from if c not in gone] or None
    return dropped


CHANGE_TAG = "changes-network"


def plan_purpose(psop: PSOP) -> Optional[str]:
    """The operator's purpose the planner decided: 'answer' or 'change' (None if it did not say)."""
    got = [t.split(":", 1)[1] for t in (psop.tags or []) if str(t).startswith("purpose:")]
    return got[0] if got and got[0] in ("answer", "change") else None


def _changes_network(card: Any, skill_id: Optional[str]) -> bool:
    sk = next((x for x in getattr(card, "skills", []) or [] if getattr(x, "id", "") == skill_id), None)
    return sk is not None and CHANGE_TAG in list(getattr(sk, "tags", []) or [])


def change_steps(psop: PSOP, agent_cards: List[Any]) -> List[str]:
    """The subtasks whose skill can change the network — as the skill's own card says (tag "changes-network")."""
    by_name = {getattr(card, "name", ""): card for card in agent_cards}
    out: List[str] = []
    for step in psop.steps:
        for index, task in enumerate(step.subtasks or []):
            card = by_name.get(task.agent)
            if card is not None and _changes_network(card, resolve_skill_id(card, task.skill)):
                out.append(f"{step.name}[{index}] {task.agent}/{task.skill}")
    return out


def check_purpose(psop: PSOP, agent_cards: List[Any]) -> List[str]:
    """A plan whose purpose is to ANSWER must not contain a step that can change the network. Live 2026-09-30: "can
    we create a new additional slice?" was planned with a step that scales out a UPF."""
    if plan_purpose(psop) != "answer":
        return []
    return [f"{c}: the operator asked to be answered, but this step changes the network" for c in change_steps(psop, agent_cards)]


def catalog_pairs(agent_cards: List[Any]) -> str:
    """Every registered agent with its skills, for a re-plan."""
    return "; ".join(f"{getattr(c, 'name', '')}: " + ", ".join(
        (getattr(sk, "name", "") or getattr(sk, "id", ""))
        + (" (changes the network)" if CHANGE_TAG in list(getattr(sk, "tags", []) or []) else "")
        for sk in getattr(c, "skills", []) or []) for c in agent_cards)


def validate_for_execution(psop: PSOP, agent_cards: List[Any]) -> Dict[str, Any]:
    """Run the topology/security validator plus the registry catalog check.

    Returns the validation summary; raises IntentExecutionError(422) on REJECT
    (same status and detail shape as ``orchestrate.validation.hooks``).
    """
    report = validate_topology(TopologyValidationInput(psop=psop))
    errors = list(report.errors)
    if not psop.steps:
        errors.append("psop: generated workflow has no steps")
    errors.extend(f"agent_catalog_check: {e}" for e in check_agent_catalog(psop, agent_cards))
    errors.extend(f"purpose_check: {e}" for e in check_purpose(psop, agent_cards))
    verdict = Verdict.REJECT if errors else report.final_verdict
    summary = {
        "final_verdict": verdict.value,
        "errors": errors,
        "warnings": list(report.warnings),
        "escalation_required": report.escalation_required,
        "checks": {name: result.model_dump(mode="json") for name, result in report.steps.items()},
        "purpose": plan_purpose(psop),
    }
    if verdict == Verdict.REJECT:
        logger.warning(f"[IntentExec] PSOP '{psop.name}' rejected by validation: {errors}")
        raise IntentExecutionError(422, {
            "message": "Workflow topology validation failed",
            "errors": errors,
            "warnings": list(report.warnings),
            "psop": psop.model_dump(mode="json"),
        })
    if verdict == Verdict.APPROVE_WITH_CONDITIONS:
        logger.warning(f"[IntentExec] PSOP '{psop.name}' approved with conditions: {report.warnings}")
    return summary


def _upstream_results(workflow_input: Any) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for upstream in getattr(workflow_input, "upstream_results", ()) or ():
        for result in getattr(upstream, "task_results", ()) or ():
            status = getattr(result, "status", "")
            rows.append({
                "step": upstream.step_name,
                "agent": result.agent_name,
                "skill": result.skill,
                "status": getattr(status, "value", status),
                "outputs": _bounded(list(result.outputs)),
                "error": result.error,
            })
    return rows


def _format_results(rows: List[Dict[str, Any]]) -> str:
    lines = []
    for row in rows:
        lines.append(f"- step {row['step']} | agent {row['agent']} | skill {row['skill']} | {row['status']}")
        if row.get("outputs"):
            lines.append(f"  outputs: {json.dumps(row['outputs'], ensure_ascii=False)[:2000]}")
        if row.get("error"):
            lines.append(f"  error: {row['error']}")
    return "\n".join(lines) or "(no upstream results)"


class IntentControlPoint(DefaultControlPoint):
    """Business callbacks for an orchestration-center-hosted PSOP run.

    on_task      : Task-T metadata {"skillId", "params", "auth"} -- skillId is
                   the agent's skill id, params carry the operator intent,
                   the step instruction and upstream results.
    on_self_task : SelfLoop steps are summarized locally (LLM, with a
                   deterministic fallback) -- no A2A-T message to itself.
    on_route     : conditional edges are evaluated by the LLM; any failure
                   denies the edge (fail closed).
    on_negotiation: the orchestration center does not auto-accept
                   Negotiation-T proposals; the task stops.
    """

    def __init__(
        self,
        agent_cards: List[Any],
        intent: str,
        context: Optional[Dict[str, Any]] = None,
        token: Optional[str] = None,
        llm: Any = None,
    ):
        super().__init__()
        self._cards = {getattr(card, "name", ""): card for card in agent_cards}
        self._intent = intent
        self._context = _json_safe(context) if context else None
        self._token = agent_token() if token is None else token
        self._llm = llm

    def _get_llm(self):
        if self._llm is None:
            from common.llm import get_llm_instance
            self._llm = get_llm_instance()
        return self._llm

    async def _ask_llm(self, prompt: str) -> str:
        _, answer = await asyncio.to_thread(self._get_llm().ask_llm, prompt)
        return answer or ""

    async def on_task(self, request) -> MessageContent:
        card = self._cards.get(request.agent_name)
        skill_id = resolve_skill_id(card, request.skill) or request.skill
        params: Dict[str, Any] = {
            "intent": self._intent,
            "question": self._intent,
            "request": self._intent,
            "instruction": request.instruction,
            "step": request.step_name,
        }
        upstream = _upstream_results(request.workflow_input)
        if upstream:
            params["upstream"] = upstream
        if self._context:
            params["context"] = self._context
        metadata: Dict[str, Any] = {"skillId": skill_id, "params": _json_safe(params)}
        if self._token:
            metadata["auth"] = self._token
        logger.info(f"[IntentExec] Task-T -> {request.agent_name}/{skill_id} (step={request.step_name})")
        return MessageContent(parts=(Part(text=request.instruction or self._intent),), metadata=metadata)

    async def on_self_task(self, request) -> TaskResult:
        results_text = _format_results(_upstream_results(request.workflow_input))
        prompt = (
            "# Role\nYou are the orchestration center summarizing a workflow step locally.\n\n"
            f"# Operator intent\n{self._intent}\n\n"
            f"# Completed steps and their outputs\n{results_text}\n\n"
            f"# Task\n{request.instruction}\n\n"
            "# Output\nA clear, structured result grounded only in the outputs above."
        )
        try:
            answer = await self._ask_llm(prompt)
            if answer.strip():
                return TaskResult.succeeded((answer,))
        except Exception as e:
            logger.warning(f"[IntentExec] Self-loop LLM unavailable, returning raw summary: {e}")
        return TaskResult.succeeded((f"{request.instruction}\n{results_text}",))

    async def on_route(self, request) -> RouteDecision:
        rows = []
        for result in request.current_results:
            status = getattr(result.status, "value", result.status)
            rows.append({"step": request.step_name, "agent": result.agent_name, "skill": result.skill,
                         "status": status, "outputs": _bounded(list(result.outputs)), "error": result.error})
        prompt = (
            "# Role\nYou are a workflow edge-condition evaluator.\n\n"
            f"# Current step\n{request.step_name}\n# Candidate next step\n{request.next_step}\n\n"
            f"# Current step results\n{_format_results(rows)}\n\n"
            f"# Condition to evaluate\n{request.condition}\n\n"
            "# Decision logic\nReturn true only when the results support the condition; otherwise false.\n"
            "# Output format\nExactly one lowercase word: true or false."
        )
        try:
            decision = (await self._ask_llm(prompt)).strip().lower().strip("` .")
        except Exception as e:
            logger.error(f"[IntentExec] Route evaluation failed, denying edge: {e}")
            return RouteDecision.deny("route evaluation unavailable")
        if decision == "true":
            return RouteDecision.allow("edge condition satisfied")
        return RouteDecision.deny("edge condition not satisfied")

    async def on_negotiation(self, request):
        return NegotiationReply.stop(
            "orchestrator.negotiation_unsupported",
            "the orchestration center does not auto-accept Negotiation-T proposals",
        )


class IntentExecutor:
    """Plans, validates and executes an operator intent via the workflow engine."""

    def __init__(
        self,
        registry_url: Optional[str] = None,
        ssl_verify: Optional[bool] = None,
        credentials_path: Optional[str] = None,
        engine_client_factory=None,
    ):
        conf = get_conf()
        self._registry_url = registry_url or conf.get("agent_registry_url", "http://127.0.0.1:5000")
        if ssl_verify is None:
            ssl_verify = str(conf.get("client_verify_server", "false")).lower() == "true"
        self._ssl_verify = ssl_verify
        if credentials_path is None:
            cred = Path(__file__).resolve().parent.parent.parent / "samples" / "agent_credentials.json"
            credentials_path = str(cred) if cred.is_file() else None
        self._cred_path = credentials_path
        # Tests inject a stub engine client; by default execute_psop owns its own
        # A2ATransport/WorkflowEngineClient (and so also emits agent_* events).
        self._engine_client_factory = engine_client_factory

    async def fetch_agent_cards(self) -> List[Any]:
        try:
            cards = await RegistryClient(self._registry_url, ssl_verify=self._ssl_verify).fetch_agent_cards()
        except Exception as e:
            logger.error(f"[IntentExec] Failed to fetch agent cards from {self._registry_url}: {e}")
            raise IntentExecutionError(503, "Agent registry unavailable") from e
        if not cards:
            raise IntentExecutionError(404, "No available agents found")
        logger.info(f"[IntentExec] Loaded {len(cards)} agent card(s) from registry")
        return cards

    async def plan(self, intent: str, agent_cards: List[Any], name: Optional[str] = None) -> PSOP:
        from orchestrate.core.intent_psop_generator import IntentPsopGenerator

        t0 = time.time()
        try:
            generator = IntentPsopGenerator()
            psop = await asyncio.to_thread(generator.generate_psop_from_intent, intent, agent_cards, name)
        except Exception as e:
            logger.error(f"[IntentExec] PSOP generation failed: {e}")
            raise IntentExecutionError(500, f"PSOP generation failed: {e}") from e
        psop.source = "ai_intent"
        logger.info(f"[IntentExec] PSOP generated: id={psop.id}, name={psop.name}, "
                    f"steps={len(psop.steps)} ({time.time() - t0:.2f}s)")
        try:
            from orchestrate.server.shared_handlers import SharedHandlers
            SharedHandlers.save_psop().handle(psop)
        except Exception as e:
            logger.warning(f"[IntentExec] PSOP auto-save failed (non-fatal): {e}")
        return psop

    async def prepare(
        self, intent: str, name: Optional[str] = None,
    ) -> tuple[PSOP, List[Any], Dict[str, Any]]:
        """Fetch cards, generate and validate the PSOP. Nothing is executed yet."""
        cards = await self.fetch_agent_cards()
        psop = await self.plan(intent, cards, name)
        repairs = repair_agent_catalog(psop, cards)
        bad = check_agent_catalog(psop, cards) + check_purpose(psop, cards)
        if not plan_purpose(psop) and change_steps(psop, cards):
            bad.append("the plan changes the network but does not say whether the operator asked for a change or "
                       "only to be answered (tags: purpose:answer / purpose:change)")
        if bad:
            # a skill NO agent has, a change in a plan that should only answer, or no stated purpose: plan once more,
            # told exactly what was wrong and what exists (never run a guessed step)
            logger.warning(f"[IntentExec] plan invalid {bad} — re-planning once")
            retry = await self.plan(f"{intent}\n\n(Planning note: an earlier plan for this request was invalid — "
                                    f"{'; '.join(bad)}. Use ONLY these agents and their skills: "
                                    f"{catalog_pairs(cards)}.)", cards, name)
            retry.user_intent = intent
            fixed = repair_agent_catalog(retry, cards)
            if not check_agent_catalog(retry, cards) and not check_purpose(retry, cards) \
                    and (plan_purpose(retry) or not plan_purpose(psop)):
                psop, repairs = retry, fixed
        if check_agent_catalog(psop, cards):                # still a step no agent can run: an answer drops it
            repairs = repairs + prune_unrunnable_answer_steps(psop, cards)
        for r in repairs:
            logger.info(f"[IntentExec] plan repaired: {r}")
        validation = validate_for_execution(psop, cards)
        if repairs:
            validation["repairs"] = repairs
        return psop, cards, validation

    async def execute(
        self,
        psop: PSOP,
        agent_cards: List[Any],
        intent: str,
        *,
        validation: Optional[Dict[str, Any]] = None,
        context: Optional[Dict[str, Any]] = None,
        lang: Optional[str] = None,
        execution_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run the PSOP with the workflow engine and return the structured outcome."""
        from orchestrate.core.model.execution_record import ExecutionRecord, ExecutionStatus

        execution_id = execution_id or str(uuid.uuid4())
        started_at = datetime.now(timezone.utc)
        final_psop = psop.model_copy(deep=True)
        subtask_index = {step.name: step for step in final_psop.steps}
        self._save_record(ExecutionRecord(
            execution_id=execution_id, psop_id=psop.id, psop_name=psop.name,
            started_at=started_at, status=ExecutionStatus.RUNNING,
        ))

        events: List[Dict[str, Any]] = []
        steps: List[Dict[str, Any]] = []
        completed = False
        runner_error: Optional[str] = None
        control_point = IntentControlPoint(agent_cards, intent, context=context)
        engine_client = self._engine_client_factory(agent_cards) if self._engine_client_factory else None

        logger.info(f"[IntentExec] Executing PSOP {psop.id} ({psop.name}) execution_id={execution_id}")
        t0 = time.time()
        try:
            async for event in execute_psop(
                psop=psop.model_dump(mode="json"),
                agent_cards=agent_cards,
                control_point=control_point,
                engine_client=engine_client,
                runtime_intent=intent,
                lang=lang or "en",
                credentials_config=self._cred_path,
                ssl_verify=self._ssl_verify,
            ):
                events.append(event)
                etype = event.get("type")
                data = event.get("data") or {}
                if etype == "task_response":
                    step = subtask_index.get(data.get("step"))
                    idx = data.get("subtask_index", 0)
                    skill = step.subtasks[idx].skill if step and 0 <= idx < len(step.subtasks) else None
                    steps.append({
                        "step": data.get("step"),
                        "subtask_index": idx,
                        "agent": data.get("agent"),
                        "skill": skill,
                        "task": data.get("task"),
                        "status": data.get("status"),
                        "outputs": data.get("outputs"),
                        "error": data.get("error") or None,
                        "error_code": data.get("error_code") or None,
                    })
                    # progress: callers polling GET /api/v1/executions/{id} see each step as it finishes
                    self._save_record(ExecutionRecord(
                        execution_id=execution_id, psop_id=psop.id, psop_name=psop.name,
                        started_at=started_at, status=ExecutionStatus.RUNNING,
                        execution_history=list(steps),
                    ))
                elif etype == "task_status_changed":
                    step = subtask_index.get(data.get("step"))
                    idx = data.get("subtask_index", 0)
                    if step and 0 <= idx < len(step.subtasks):
                        try:
                            step.subtasks[idx].status = PsopTaskStatus(data.get("status"))
                        except ValueError:
                            pass
                elif etype == "complete":
                    completed = True
                elif etype == "error" and not data.get("step"):
                    runner_error = data.get("error") or "Execution failed"
        except Exception as e:
            logger.error(f"[IntentExec] Workflow execution failed: {e}", exc_info=True)
            runner_error = f"{type(e).__name__}: {e}"
            completed = False
        finally:
            if engine_client is not None:
                try:
                    await engine_client.close()
                except Exception:
                    pass

        error = None
        if not completed:
            failed = next((s for s in steps if s.get("status") == "failed" and s.get("error")), None)
            error = (f"{failed['step']}/{failed['agent']}: {failed['error']}" if failed
                     else runner_error or "Workflow did not complete")
        duration = time.time() - t0
        logger.info(f"[IntentExec] Execution {execution_id} finished: completed={completed}, "
                    f"tasks={len(steps)}, duration={duration:.2f}s{', error=' + error if error else ''}")

        self._save_record(ExecutionRecord(
            execution_id=execution_id, psop_id=psop.id, psop_name=psop.name,
            started_at=started_at, completed_at=datetime.now(timezone.utc),
            status=ExecutionStatus.SUCCESS if completed else ExecutionStatus.FAILED,
            execution_history=steps, final_psop=final_psop.model_dump(mode="json"),
            events=events, error=error,
        ))
        self._audit(psop, execution_id, completed, len(steps), error)
        return {
            "execution_id": execution_id,
            "mode": "workflow-engine",
            "psop": psop.model_dump(mode="json"),
            "validation": validation,
            "steps": steps,
            "completed": completed,
            "error": error,
            "duration_s": round(duration, 3),
        }

    @staticmethod
    def _save_record(record) -> None:
        try:
            from common.custom import HandlerRegistry, InterfaceType
            HandlerRegistry.get_handler(InterfaceType.SAVE_EXECUTION_RECORD).handle(record)
        except Exception as e:
            logger.error(f"[IntentExec] Failed to save execution record {record.execution_id}: {e}")

    @staticmethod
    def _audit(psop: PSOP, execution_id: str, completed: bool, tasks: int, error: Optional[str]) -> None:
        try:
            audit_logger.audit({
                "object_name": OperationObject.PSOP,
                "operation_name": OperationName.EXECUTE_PSOP,
                "level": LogLevel.MINOR,
                "result": OperationResult.SUCCESS if completed else OperationResult.FAILURE,
                "details": {"id": psop.id, "name": psop.name, "execution_id": execution_id,
                            "tasks": tasks, "error": error},
            })
        except Exception as e:
            logger.warning(f"[IntentExec] Audit log failed: {e}")
