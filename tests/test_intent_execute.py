# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# All Rights Reserved.
#
# SPDX-License-Identifier: Apache-2.0

"""POST /api/v1/orchestrate/execute: intent -> PSOP -> validate -> workflow engine.

The registry, the LLM (PSOP generator / route evaluator) and the A2A-T
transport are mocked; the real workflow engine (execute_psop +
WorkflowExecutor) runs against a recording stub engine client.
"""

import asyncio
import json
import os
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.responses import PlainTextResponse
from fastapi.testclient import TestClient
from google.protobuf.json_format import ParseDict
from a2a.types import AgentCard
from workflow_engine import MessageContent, NegotiationStop, StubWorkflowEngineClient
from workflow_engine.core.models import ReceivedMessage, SendMessageResult

_prev_testing = os.environ.get("TESTING")
os.environ["TESTING"] = "True"

from orchestrate.core.model.psop import PSOP  # noqa: E402
from orchestrate.runtime import intent_executor as ie  # noqa: E402
from orchestrate.server import external_api  # noqa: E402
from orchestrate.server.frontend_support_server import app  # noqa: E402
from orchestrate.registry_client.client import AgentRegistryClient, registry_auth_headers  # noqa: E402


def _restore_testing_env():
    if _prev_testing is not None:
        os.environ["TESTING"] = _prev_testing
    else:
        os.environ.pop("TESTING", None)


import atexit  # noqa: E402
atexit.register(_restore_testing_env)

URL = "/api/v1/orchestrate/execute"


# ---------------------------------------------------------------- fixtures --

def _card(name, skills):
    return ParseDict({
        "name": name, "description": f"{name} agent", "version": "1.0.0",
        "provider": {"organization": "tossicore"},
        "defaultInputModes": ["application/json"], "defaultOutputModes": ["application/json"],
        "capabilities": {"streaming": True},
        "skills": [{"id": sid, "name": sid.replace("-", " ").title(), "description": sid, "tags": []}
                   for sid in skills],
        "supportedInterfaces": [{"protocolBinding": "HTTP+JSON", "protocolVersion": "1.0.0",
                                 "url": f"http://{name}.tossi:8000"}],
    }, AgentCard())


CARDS = [
    _card("tossicore-cp-agent", ["perceive-core", "diagnose-core", "remediate", "verify-core"]),
    _card("master-agent", ["judge"]),
]


def _step(name, agent, skill, desc, nxt=None, condition="", step_type="AllSuccess"):
    return {"name": name, "type": step_type,
            "subtasks": [{"description": desc, "agent": agent, "skill": skill}],
            "next": [{"step": nxt, "condition": condition}] if nxt else None}


def _psop(*steps, name="heal cp"):
    return PSOP.model_validate({"name": name, "steps": list(steps)})


def _heal_psop():
    # skill given as the display NAME for s1 (what the generator shows the LLM)
    return _psop(
        _step("step1", "tossicore-cp-agent", "Diagnose Core", "diagnose the active fault", "step2"),
        _step("step2", "tossicore-cp-agent", "remediate", "apply the fix"),
    )


class RecordingEngineClient(StubWorkflowEngineClient):
    """Stub A2A-T client: records Task-T content, answers COMPLETED (or REJECTED)."""

    def __init__(self, reject_agents=(), gate: asyncio.Event = None):
        super().__init__()
        self.reject_agents = set(reject_agents)
        self.gate = gate
        self.closed = False

    async def dispatch(self, request, content, callbacks=None):
        self.sent.append((request.agent_name, content))
        if self.gate is not None:
            await self.gate.wait()
        if request.agent_name in self.reject_agents:
            return SendMessageResult(task_state="TASK_STATE_REJECTED", failure_code="remote.task_rejected",
                                     failure_message="unauthenticated: agent token required")
        payload = json.dumps({"skill": content.metadata["skillId"], "resolved": True})
        return SendMessageResult(task_state="TASK_STATE_COMPLETED",
                                 received_messages=(ReceivedMessage(message=MessageContent.text(payload)),))

    async def close(self):
        self.closed = True


class FakeRegistryClient:
    cards = CARDS
    error = None
    instances = []

    def __init__(self, url, ssl_verify=True):
        self.url, self.ssl_verify = url, ssl_verify
        FakeRegistryClient.instances.append(self)

    async def fetch_agent_cards(self):
        if FakeRegistryClient.error:
            raise FakeRegistryClient.error
        return list(FakeRegistryClient.cards)


class FakeGenerator:
    psop_factory = staticmethod(_heal_psop)
    error = None
    calls = []

    def generate_psop_from_intent(self, user_intent, agent_cards, workflow_name=None):
        FakeGenerator.calls.append((user_intent, [c.name for c in agent_cards], workflow_name))
        if FakeGenerator.error:
            raise FakeGenerator.error
        psop = FakeGenerator.psop_factory()
        psop.user_intent = user_intent
        return psop


@pytest.fixture
def env(monkeypatch):
    """Direct-execution environment with everything external mocked."""
    FakeRegistryClient.cards, FakeRegistryClient.error, FakeRegistryClient.instances = CARDS, None, []
    FakeGenerator.psop_factory, FakeGenerator.error, FakeGenerator.calls = staticmethod(_heal_psop), None, []
    engine = {"client": RecordingEngineClient()}

    def make_executor():
        return ie.IntentExecutor(registry_url="http://registry.test:5000", ssl_verify=False,
                                 credentials_path="", engine_client_factory=lambda cards: engine["client"])

    monkeypatch.setenv("TOSSI_AGENT_TOKEN", "agent-secret")
    monkeypatch.setattr(ie, "RegistryClient", FakeRegistryClient)
    monkeypatch.setattr(external_api, "IntentExecutor", make_executor)
    monkeypatch.setattr(external_api, "configured_host_agent", lambda: None)
    monkeypatch.setattr(ie, "audit_logger", MagicMock())
    records = []
    save_record = MagicMock()
    save_record.handle.side_effect = lambda record: records.append(record.model_copy(deep=True))
    save_psop = MagicMock()
    with patch("orchestrate.core.intent_psop_generator.IntentPsopGenerator", FakeGenerator), \
         patch("orchestrate.server.shared_handlers.SharedHandlers.save_psop", return_value=save_psop), \
         patch("common.custom.HandlerRegistry.get_handler", return_value=save_record):
        yield {"engine": engine, "records": records, "save_psop": save_psop}


@pytest.fixture
def client(env):
    with TestClient(app) as c:
        yield c


# ------------------------------------------------------------ API: happy --

def test_intent_alias_generates_validates_and_executes(client, env):
    resp = client.post(URL, json={"intent": "heal the control plane", "context": {"fault_id": "F-7"}})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "success" and body["message"] == "Workflow executed"
    data = body["data"]
    assert data["completed"] is True and data["error"] is None
    assert data["mode"] == "workflow-engine"
    assert data["psop"]["name"] == "heal cp" and data["psop"]["source"] == "ai_intent"
    assert data["validation"]["final_verdict"] == "approve"
    assert [(s["step"], s["agent"], s["skill"], s["status"]) for s in data["steps"]] == [
        ("step1", "tossicore-cp-agent", "Diagnose Core", "success"),
        ("step2", "tossicore-cp-agent", "remediate", "success"),
    ]
    assert data["steps"][0]["outputs"] == [json.dumps({"skill": "diagnose-core", "resolved": True})]

    # generator got the intent + registry cards; plan saved like /orchestrate/intent
    assert FakeGenerator.calls == [("heal the control plane", ["tossicore-cp-agent", "master-agent"], None)]
    env["save_psop"].handle.assert_called_once()
    assert FakeRegistryClient.instances[0].url == "http://registry.test:5000"

    # Task-T metadata the TossiCore agents dispatch on
    sent = env["engine"]["client"].sent
    assert [agent for agent, _ in sent] == ["tossicore-cp-agent", "tossicore-cp-agent"]
    first, second = sent[0][1].metadata, sent[1][1].metadata
    assert first["skillId"] == "diagnose-core"          # display name resolved to the skill id
    assert second["skillId"] == "remediate"
    assert first["auth"] == "agent-secret"
    assert first["params"]["intent"] == "heal the control plane"
    assert first["params"]["question"] == "heal the control plane"
    assert first["params"]["instruction"] == "diagnose the active fault"
    assert dict(first["params"]["context"]) == {"fault_id": "F-7"}
    assert "upstream" not in first["params"]
    assert second["params"]["upstream"][0]["skill"] == "Diagnose Core"
    assert second["params"]["upstream"][0]["status"] == "success"
    assert sent[0][1].parts[0].text == "diagnose the active fault"
    assert env["engine"]["client"].closed

    # execution record: RUNNING at start, SUCCESS at the end, same id as returned
    records = env["records"]
    assert [r.status.value for r in records] == ["running", "success"]
    assert {r.execution_id for r in records} == {data["execution_id"]}
    assert [t["status"] for s in records[-1].final_psop["steps"] for t in s["subtasks"]] == ["success", "success"]


def test_task_field_still_accepted(client, env):
    resp = client.post(URL, json={"task": "diagnose the core", "name": "diag"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["completed"] is True
    assert FakeGenerator.calls[0][0] == "diagnose the core"
    assert FakeGenerator.calls[0][2] == "diag"


@pytest.mark.parametrize("payload", [{}, {"name": "x"}, {"intent": "   "}, {"task": ""}])
def test_missing_or_blank_intent_is_422(client, env, payload):
    resp = client.post(URL, json=payload)
    assert resp.status_code == 422
    assert env["engine"]["client"].sent == []


def test_no_agent_token_sends_no_auth(client, env, monkeypatch):
    monkeypatch.delenv("TOSSI_AGENT_TOKEN", raising=False)
    resp = client.post(URL, json={"intent": "heal"})
    assert resp.status_code == 200
    assert "auth" not in env["engine"]["client"].sent[0][1].metadata


# --------------------------------------------------------- API: rejected --

def test_cyclic_plan_is_rejected_and_not_executed(client, env):
    FakeGenerator.psop_factory = staticmethod(lambda: _psop(
        _step("step1", "tossicore-cp-agent", "diagnose-core", "a", "step2"),
        _step("step2", "tossicore-cp-agent", "remediate", "b", "step1"),
    ))
    resp = client.post(URL, json={"intent": "loop forever"})
    assert resp.status_code == 422
    detail = resp.json()["message"]
    assert detail["message"] == "Workflow topology validation failed"
    assert any(e.startswith("cycle_check") for e in detail["errors"])
    assert detail["psop"]["name"] == "heal cp"
    assert env["engine"]["client"].sent == []
    assert env["records"] == []


def test_unregistered_agent_or_skill_is_rejected(client, env):
    FakeGenerator.psop_factory = staticmethod(lambda: _psop(
        _step("step1", "ghost-agent", "diagnose-everything", "a", "step2"),
        _step("step2", "tossicore-cp-agent", "reboot-the-world", "b"),
    ))
    resp = client.post(URL, json={"intent": "hallucinated plan"})
    assert resp.status_code == 422
    errors = resp.json()["message"]["errors"]
    assert "agent_catalog_check: step1[0]: agent 'ghost-agent' is not registered" in errors
    assert "agent_catalog_check: step2[0]: agent 'tossicore-cp-agent' has no skill 'reboot-the-world'" in errors
    assert env["engine"]["client"].sent == []
    assert len(FakeGenerator.calls) == 2 and "Use ONLY these agents" in FakeGenerator.calls[1][0]   # re-planned once


def test_a_skill_planned_on_the_wrong_agent_is_moved_to_the_one_that_has_it(client, env):
    """Live 2026-09-30: 'Inventory' (the master's skill) was planned on infra-agent and the intent was rejected."""
    FakeGenerator.psop_factory = staticmethod(lambda: _psop(
        _step("step1", "tossicore-cp-agent", "judge", "check the inventory", "step2"),
        _step("step2", "tossicore-cp-agent", "diagnose-core", "b"),
    ))
    resp = client.post(URL, json={"intent": "can we create a new additional slice?"})
    assert resp.status_code == 200, resp.text
    assert len(FakeGenerator.calls) == 1                                     # repaired without a re-plan
    sent = env["engine"]["client"].sent
    assert [agent for agent, _ in sent] == ["master-agent", "tossicore-cp-agent"]   # step1 went to the owner


CHANGE_CARDS = [
    ParseDict({"name": "infra-agent", "description": "infra", "version": "1.0.0", "provider": {"organization": "tossicore"},
               "defaultInputModes": ["application/json"], "defaultOutputModes": ["application/json"],
               "capabilities": {"streaming": True},
               "skills": [{"id": "perceive-core", "name": "Perceive Core", "description": "look", "tags": ["5gc"]},
                          {"id": "execute", "name": "Execute", "description": "change",
                           "tags": ["5gc", "changes-network"]}],
               "supportedInterfaces": [{"protocolBinding": "HTTP+JSON", "protocolVersion": "1.0.0",
                                        "url": "http://infra-agent.tossi:8000"}]}, AgentCard()),
]


def _tagged(psop, *tags):
    psop.tags = list(tags)
    return psop


def test_a_question_is_never_planned_as_a_change(client, env):
    """Live 2026-09-30: "can we create a new additional slice?" was planned with a step that scales out a UPF. The
    planner decides the purpose (no keyword rules); a plan that should only answer may not change the network."""
    FakeRegistryClient.cards = CHANGE_CARDS
    plans = iter([_tagged(_psop(_step("step1", "infra-agent", "perceive-core", "check", "step2"),
                                _step("step2", "infra-agent", "execute", "scale out a UPF")), "purpose:answer"),
                  _tagged(_psop(_step("step1", "infra-agent", "perceive-core", "check what a new slice needs")),
                          "purpose:answer")])
    FakeGenerator.psop_factory = staticmethod(lambda: next(plans))
    resp = client.post(URL, json={"intent": "can we create a new additional slice?"})
    assert resp.status_code == 200, resp.text
    assert len(FakeGenerator.calls) == 2 and "changes the network" in FakeGenerator.calls[1][0]
    assert [agent for agent, _ in env["engine"]["client"].sent] == ["infra-agent"]      # only the look ran


def test_a_question_that_keeps_planning_a_change_is_refused(client, env):
    FakeRegistryClient.cards = CHANGE_CARDS
    FakeGenerator.psop_factory = staticmethod(lambda: _tagged(_psop(_step("step1", "infra-agent", "execute", "x")),
                                                              "purpose:answer"))
    resp = client.post(URL, json={"intent": "is a second UPF possible?"})
    assert resp.status_code == 422
    assert any(e.startswith("purpose_check:") for e in resp.json()["message"]["errors"])
    assert env["engine"]["client"].sent == []


def test_an_instruction_is_planned_and_run_as_a_change(client, env):
    FakeRegistryClient.cards = CHANGE_CARDS
    FakeGenerator.psop_factory = staticmethod(lambda: _tagged(_psop(_step("step1", "infra-agent", "execute",
                                                                          "add a UPF")), "purpose:change"))
    resp = client.post(URL, json={"intent": "add another UPF for a new slice"})
    assert resp.status_code == 200, resp.text
    assert len(FakeGenerator.calls) == 1 and [a for a, _ in env["engine"]["client"].sent] == ["infra-agent"]


def test_a_change_plan_that_does_not_state_its_purpose_is_planned_again(client, env):
    FakeRegistryClient.cards = CHANGE_CARDS
    plans = iter([_psop(_step("step1", "infra-agent", "execute", "x")),
                  _tagged(_psop(_step("step1", "infra-agent", "perceive-core", "x")), "purpose:answer")])
    FakeGenerator.psop_factory = staticmethod(lambda: next(plans))
    resp = client.post(URL, json={"intent": "what would another UPF take?"})
    assert resp.status_code == 200, resp.text
    assert len(FakeGenerator.calls) == 2


def test_a_plan_that_is_fixed_by_the_re_plan_runs(client, env):
    plans = iter([_psop(_step("step1", "tossicore-cp-agent", "reboot-the-world", "a")),
                  _psop(_step("step1", "tossicore-cp-agent", "diagnose-core", "a"))])
    FakeGenerator.psop_factory = staticmethod(lambda: next(plans))
    resp = client.post(URL, json={"intent": "check the core"})
    assert resp.status_code == 200, resp.text
    assert len(FakeGenerator.calls) == 2 and FakeGenerator.calls[1][0].startswith("check the core")


def test_registry_unavailable_is_503(client, env):
    FakeRegistryClient.error = RuntimeError("connection refused")
    resp = client.post(URL, json={"intent": "heal"})
    assert resp.status_code == 503
    assert resp.json()["message"] == "Agent registry unavailable"


def test_empty_registry_is_404(client, env):
    FakeRegistryClient.cards = []
    resp = client.post(URL, json={"intent": "heal"})
    assert resp.status_code == 404


def test_generation_failure_is_500(client, env):
    FakeGenerator.error = RuntimeError("LLM call failed")
    resp = client.post(URL, json={"intent": "heal"})
    assert resp.status_code == 500
    assert "PSOP generation failed" in resp.json()["message"]
    assert env["engine"]["client"].sent == []


# ----------------------------------------------------------- API: outcome --

def test_agent_failure_is_reported_in_outcome(client, env):
    env["engine"]["client"] = RecordingEngineClient(reject_agents={"tossicore-cp-agent"})
    resp = client.post(URL, json={"intent": "heal"})
    assert resp.status_code == 200
    body = resp.json()
    data = body["data"]
    assert data["completed"] is False
    assert data["error"] == "step1/tossicore-cp-agent: unauthenticated: agent token required"
    assert body["message"].startswith("Workflow execution failed")
    assert [(s["step"], s["status"]) for s in data["steps"]] == [("step1", "failed")]   # step2 never ran
    assert data["steps"][0]["error_code"] == "remote.task_rejected"
    assert env["records"][-1].status.value == "failed"
    assert env["records"][-1].error == data["error"]


def test_wait_false_returns_202_and_finishes_in_background(client, env):
    resp = client.post(URL, json={"intent": "heal", "wait": False})
    assert resp.status_code == 202, resp.text
    data = resp.json()["data"]
    assert data["status_url"] == f"/api/v1/executions/{data['execution_id']}"
    assert data["validation"]["final_verdict"] == "approve"
    deadline = time.time() + 10
    while time.time() < deadline and not (env["records"] and env["records"][-1].status.value != "running"):
        time.sleep(0.05)
    assert env["records"][-1].status.value == "success"
    assert env["records"][-1].execution_id == data["execution_id"]


def test_host_agent_path_kept_when_configured(env, monkeypatch):
    monkeypatch.setattr(external_api, "configured_host_agent", lambda: "Host Agent")
    dispatch = AsyncMock(return_value=PlainTextResponse("sse"))
    monkeypatch.setattr(external_api, "dispatch_intent_sse", dispatch)
    monkeypatch.setattr(external_api, "get_agent_cards", AsyncMock(return_value=CARDS))
    with TestClient(app) as c:
        resp = c.post(URL, json={"intent": "heal via host"})
    assert resp.status_code == 200 and resp.text == "sse"
    dispatch.assert_awaited_once_with(CARDS, "heal via host", target_agent="Host Agent", lang=None)
    assert FakeGenerator.calls == []
    assert env["engine"]["client"].sent == []


@pytest.mark.asyncio
async def test_started_run_survives_client_disconnect(env):
    """Cancelling the request must not abort a workflow that already started."""
    gate = asyncio.Event()
    env["engine"]["client"] = RecordingEngineClient(gate=gate)
    body = external_api.ExecuteRequest.model_validate({"intent": "heal"})
    handler = asyncio.create_task(external_api.execute_workflow(request=None, body=body, lang=None, _=True))
    for _ in range(200):
        if env["engine"]["client"].sent:
            break
        await asyncio.sleep(0.01)
    assert env["engine"]["client"].sent, "execution did not start"
    handler.cancel()
    with pytest.raises(asyncio.CancelledError):
        await handler
    gate.set()
    await asyncio.wait_for(asyncio.gather(*list(external_api._running_executions)), timeout=10)
    assert env["records"][-1].status.value == "success"
    assert len(env["engine"]["client"].sent) == 2


# ------------------------------------------------------- unit: helpers/CP --

def test_resolve_skill_id():
    cp = CARDS[0]
    assert ie.resolve_skill_id(cp, "diagnose-core") == "diagnose-core"
    assert ie.resolve_skill_id(cp, "Diagnose Core") == "diagnose-core"
    assert ie.resolve_skill_id(cp, "VERIFY-CORE") == "verify-core"
    assert ie.resolve_skill_id(cp, "nope") is None
    assert ie.resolve_skill_id(None, "diagnose-core") is None


def test_self_loop_steps_skip_catalog_check():
    psop = _psop(
        _step("step1", "tossicore-cp-agent", "diagnose-core", "a", "step2"),
        _step("step2", "orchestrator", "summarize", "sum up", step_type="SelfLoop"),
    )
    assert ie.check_agent_catalog(psop, CARDS) == []


@pytest.mark.parametrize("value,expected", [("", None), ("  ", None), ("Host Agent", "Host Agent"),
                                            ('"Workbench Agent"', "Workbench Agent")])
def test_configured_host_agent(monkeypatch, value, expected):
    monkeypatch.setattr(ie, "get_conf", lambda: {"workflow_host_agent_name": value})
    assert ie.configured_host_agent() == expected


def test_configured_host_agent_unset(monkeypatch):
    monkeypatch.setattr(ie, "get_conf", lambda: {})
    assert ie.configured_host_agent() is None


def _llm(answer=None, error=None):
    llm = MagicMock()
    if error:
        llm.ask_llm.side_effect = error
    else:
        llm.ask_llm.return_value = ("", answer)
    return llm


def _route_request(condition="fault found"):
    result = MagicMock(agent_name="tossicore-cp-agent", skill="diagnose-core", outputs=("fault found",), error=None)
    result.status.value = "success"
    return MagicMock(step_name="step1", next_step="step2", condition=condition, current_results=(result,))


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,error,allowed", [("true", None, True), ("False.", None, False),
                                                  ("maybe", None, False), (None, RuntimeError("down"), False)])
async def test_on_route_fails_closed(answer, error, allowed):
    cp = ie.IntentControlPoint(CARDS, "heal", token="", llm=_llm(answer, error))
    decision = await cp.on_route(_route_request())
    assert decision.allowed is allowed


@pytest.mark.asyncio
async def test_on_negotiation_stops():
    cp = ie.IntentControlPoint(CARDS, "heal", token="")
    reply = await cp.on_negotiation(MagicMock())
    assert isinstance(reply, NegotiationStop)


@pytest.mark.asyncio
async def test_on_self_task_uses_llm_with_fallback():
    request = MagicMock(instruction="summarize", workflow_input=MagicMock(upstream_results=()))
    ok = await ie.IntentControlPoint(CARDS, "heal", token="", llm=_llm("summary")).on_self_task(request)
    assert ok.success and ok.outputs == ("summary",)
    fallback = await ie.IntentControlPoint(CARDS, "heal", token="",
                                           llm=_llm(error=RuntimeError("down"))).on_self_task(request)
    assert fallback.success and fallback.outputs[0].startswith("summarize")


# ------------------------------------------------ registry client token --

@pytest.mark.parametrize("registry,agent,expected", [
    ("", "", {}),
    ("", "agent-tok", {"Authorization": "Bearer agent-tok"}),
    ("reg-tok", "agent-tok", {"Authorization": "Bearer reg-tok"}),
])
def test_registry_auth_headers(monkeypatch, registry, agent, expected):
    monkeypatch.setenv("TOSSI_REGISTRY_TOKEN", registry)
    monkeypatch.setenv("TOSSI_AGENT_TOKEN", agent)
    assert registry_auth_headers() == expected


@pytest.mark.asyncio
async def test_agent_registry_client_sends_token(monkeypatch):
    monkeypatch.setenv("TOSSI_REGISTRY_TOKEN", "reg-tok")
    client = AgentRegistryClient("http://registry.test:5000", ssl_verify=False)
    try:
        http = await client._get_client()
        assert http.headers["Authorization"] == "Bearer reg-tok"
    finally:
        await client.close()


# ------------------------------------------------------------ API: operator auth --

def test_execute_needs_the_operator_token_when_one_is_configured(client, env, monkeypatch):
    monkeypatch.setenv("TOSSI_OPERATOR_TOKEN", "operator-secret")
    assert client.post(URL, json={"intent": "heal the control plane"}).status_code == 401
    bad = client.post(URL, json={"intent": "heal"}, headers={"Authorization": "Bearer agent-secret"})
    assert bad.status_code == 401                                              # the AGENT token is not enough
    assert env["engine"]["client"].sent == []                                  # nothing reached an agent
    assert client.get("/api/v1/orchestrate/execute/psop-1").status_code == 401
    ok = client.post(URL, json={"intent": "heal the control plane"}, headers={"Authorization": "Bearer operator-secret"})
    assert ok.status_code == 200, ok.text


QA_CARDS = [
    _card("tossicore-cp-agent", ["investigate", "diagnose-core"]),
    _card("tossicore-upf-agent", ["investigate"]),
    _card("cu-agent", ["investigate"]),
    _card("master-agent", ["judge"]),
]


def test_a_question_drops_a_step_no_agent_can_run_and_answers_with_the_rest(client, env):
    """Live 2026-10-20: "show me the pdu session qos" — three good Investigate steps, then 'synthesize the findings'
    on master-agent (no Investigate skill): the question was refused twice ("has no skill 'Investigate'"). The caller
    writes the answer from the steps' results, so an answer-only plan runs without that step."""
    FakeRegistryClient.cards = QA_CARDS

    def plan():
        p = _tagged(_psop(_step("step1", "tossicore-cp-agent", "Investigate", "QoS from the SMF", "step2"),
                          _step("step2", "tossicore-upf-agent", "Investigate", "QoS rules in the UPF", "step3"),
                          _step("step3", "cu-agent", "Investigate", "QoS flows at the CU", "step4"),
                          _step("step4", "master-agent", "Investigate", "synthesize the findings"),
                          name="Show PDU Session QoS"), "purpose:answer")
        p.steps[3].context_from = ["*"]
        return p
    FakeGenerator.psop_factory = staticmethod(plan)
    resp = client.post(URL, json={"intent": "show me the pdu session qos"})
    assert resp.status_code == 200, resp.text
    assert [agent for agent, _ in env["engine"]["client"].sent] == ["tossicore-cp-agent", "tossicore-upf-agent", "cu-agent"]
    repairs = resp.json()["data"]["validation"]["repairs"]
    assert any("step4[0]: master-agent has no skill 'Investigate' — dropped" in r for r in repairs)


def test_a_change_with_a_step_no_agent_can_run_is_still_refused(client, env):
    FakeRegistryClient.cards = QA_CARDS
    FakeGenerator.psop_factory = staticmethod(lambda: _tagged(_psop(
        _step("step1", "tossicore-cp-agent", "diagnose-core", "look", "step2"),
        _step("step2", "master-agent", "Investigate", "x")), "purpose:change"))
    resp = client.post(URL, json={"intent": "fix the core"})
    assert resp.status_code == 422
    assert env["engine"]["client"].sent == []


def test_pruning_relinks_the_graph_around_a_removed_middle_step():
    from orchestrate.runtime.intent_executor import prune_unrunnable_answer_steps
    p = _tagged(_psop(_step("step1", "tossicore-cp-agent", "investigate", "a", "step2"),
                      _step("step2", "master-agent", "Investigate", "b", "step3"),
                      _step("step3", "cu-agent", "investigate", "c")), "purpose:answer")
    p.steps[2].context_from = ["step2", "step1"]
    out = prune_unrunnable_answer_steps(p, QA_CARDS)
    assert len(out) == 1 and [s.name for s in p.steps] == ["step1", "step3"]
    assert [j.step for j in p.steps[0].next] == ["step3"] and p.steps[1].context_from == ["step1"]
