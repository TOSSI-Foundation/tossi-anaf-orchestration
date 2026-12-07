<!-- SPDX-FileCopyrightText: 2026 TOSSI Foundation -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

<p align="center">
  <img src="docs/images/tossi_logo.webp" width="96" alt="TOSSI logo">
</p>

<h1 align="center">TOSSI ANAF Orchestration</h1>

<p align="center">
  Intents and workflows across the TOSSI agents: an operator's intent becomes a plan of agent steps that is checked, run and recorded.
</p>

<p align="center">
  <a href="https://github.com/TOSSI-Foundation/TOSSI-ANAF"><b>TOSSI ANAF agents</b></a>
  &nbsp;·&nbsp;
  <a href="https://github.com/TOSSI-Foundation/tossi-anaf-registry">Registry</a>
  &nbsp;·&nbsp;
  <a href="https://tossi.org/docs/">Documentation</a>
  &nbsp;·&nbsp;
  <a href="#build-from-source">Build from source</a>
</p>

## Overview

TOSSI ANAF Orchestration is the orchestration service of TOSSI ANAF (Autonomous Network Agentic Framework). It reads
the agents' Agent Cards from [TOSSI ANAF Registry](https://github.com/TOSSI-Foundation/tossi-anaf-registry), turns
an intent into a workflow of agent skills (a PSOP), checks the workflow, and runs it by calling the
[TOSSI ANAF agents](https://github.com/TOSSI-Foundation/TOSSI-ANAF) over A2A-T. The TOSSI ANAF master agent sends its
repair intents here.

TOSSI ANAF Orchestration is based on the A2A-T Orchestration Center of the OpenAN project
([project-openan/orchestration-center](https://github.com/project-openan/orchestration-center), Huawei Technologies).

On the TOSSI platform it runs as a container, installed with the NMS and the agents by `./tossi install`
(TOSSI-DEPLOY).

| Item | Value |
|---|---|
| Version | 1.0.0 (`pyproject.toml`) |
| Language | Python 3.12 (backend, FastAPI), JavaScript (workflow designer, React and Vite) |
| Port | 5001 |
| Licence | Apache-2.0 |

## Features

| Feature | Description |
|---|---|
| Intent to workflow | Generates a PSOP (Parallel-Standard Operation Process) from a natural-language intent, using a model and the Agent Cards in the registry. |
| Workflow from a document | Turns a business process (PreFlow, or a PDF) into a PSOP. |
| Workflow search | Finds stored workflows that match an intent. |
| Validation | Checks a PSOP before it is saved or run: topology (cycles, orphan steps), security boundaries, and that every agent and skill exists in the registry. A rejected plan is never run. |
| Execution | Runs a PSOP with the workflow engine and keeps an execution record for each run. |
| Workflow designer | A web front end (`workflow-designer/`) to view the agents and design and run workflows. |
| Storage | Workflows and execution records in files or in PostgreSQL. |
| Users | Login, logout and password change for the web interface. |

## What TOSSI adds

The TOSSI Foundation changes, as listed in [NOTICE](NOTICE) and the git history:

- **Direct intent execution** (`orchestrate/runtime/intent_executor.py`). `POST /api/v1/orchestrate/execute` runs
  intent, PSOP, validation and workflow engine inside this service when no host agent is configured. Each subtask
  is sent to its agent over A2A-T with `skillId`, `params` and `auth` metadata, the Task-T form the TOSSI ANAF agents
  use. With `wait=false` the call answers 202 after validation.
- **Operator token.** Routes that make agents act need `Authorization: Bearer` with `TOSSI_OPERATOR_TOKEN` when it
  is set.
- **Registry write token.** Writes to the registry carry `TOSSI_REGISTRY_TOKEN` (or `TOSSI_AGENT_TOKEN`).
- **Default admin.** On the first start an `admin` user is created, and its password must be changed at the first
  login.
- Renamed to TOSSI ANAF Orchestration and adapted to run with the TOSSI agents.

## How it works

1. Fetch the Agent Cards from the registry.
2. Generate a PSOP from the intent and save it.
3. Validate it. A rejected plan returns 422 and nothing runs.
4. Run it with the workflow engine: each subtask goes to its agent over A2A-T.
5. Return the outcome (execution ID, PSOP, validation, the response of each step) and save it as an execution record.

When `workflow_host_agent_name` is configured, the intent is sent to that host agent instead and its events are
streamed back (SSE).

The HTTP API has two groups of routes:

| Prefix | Use |
|---|---|
| `/api/v1` | External API: `orchestrate/sop`, `orchestrate/intent`, `orchestrate/search`, `orchestrate/execute`, `orchestrate/psop/{id}`, `executions` |
| `/rest/v1/orchestrate` | Web interface: users, workflows, generation from an intent or a PreFlow, PDF parsing, workflow search, Agent Cards, templates, execution records |

## Getting started

### Configuration

The server reads `etc/conf/server.conf`. The container entrypoint writes these environment variables into it:

| Variable | Default in the image | Description |
|---|---|---|
| `ORCH_IP`, `ORCH_PORT` | `0.0.0.0`, `5001` | Listen address and port |
| `ORCH_ENABLE_HTTPS` | `false` | HTTPS; certificates in `etc/ssl/` |
| `AGENT_REGISTRY_URL` | | The registry, for example `https://tossi-anaf-registry:5000` |
| `PERSISTENCE_MODE` | `file` | `file` or `postgresql`, with `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USERNAME`, `DB_PASSWORD` |
| `LLM_CHAT_MODEL`, `LLM_CHAT_URL`, `LLM_CHAT_API_KEY` | | The chat model used to generate PSOPs |
| `A2AT_LLM_*` | | Model settings of the A2A-T SDK, in `.env` (see `.env.example`) |
| `TOSSI_OPERATOR_TOKEN` | | Token for the routes that make agents act; unset means open (development) |
| `TOSSI_REGISTRY_TOKEN` | | Token for writes to the registry |

### Run

```bash
docker run -p 5001:5001 -e AGENT_REGISTRY_URL=https://tossi-anaf-registry:5000 tossi-anaf-orchestration:<version>
```

Without a container: `pip install -r requirements.txt`, then `python3 -m orchestrate.start`. `bin/start.sh` and
`etc/systemd/` are for an installation as a service.

## Build from source

```bash
docker build -t tossi-anaf-orchestration:<version> .
docker build -t workflow-designer:<version> workflow-designer   # optional web front end (nginx, port 80)
```

Tests:

```bash
pip install -r requirements.txt
python -m pytest tests
```

## Project layout

```text
orchestrate/          backend: server and API, PSOP generation, validation, runtime, registry client
common/               configuration, certificates, model access, logging, utilities
database/             user store and database helpers
data/                 workflow storage and templates
prompt_resources/     prompt scenarios, slots and templates
etc/                  server configuration and systemd unit
bin/                  start, stop and install scripts
samples/              sample A2A-T agents and Agent Cards
workflow-designer/    web front end
tests/                tests
```

## License

Licensed under the Apache License, Version 2.0 (see [LICENSE](LICENSE)). This repository contains code from the A2A-T
Orchestration Center, Copyright (c) 2026 Huawei Technologies Co., Ltd.; the original notices are kept in the source
files and in [NOTICE](NOTICE). Files written by the TOSSI Foundation carry its copyright line.

## References

| Project | Use in this repository | Licence |
|---|---|---|
| [A2A-T Orchestration Center](https://github.com/project-openan/orchestration-center) (OpenAN, Huawei) | Upstream project this repository is based on | Apache-2.0 |
| [A2A-T SDK](https://github.com/project-openan/a2a-t-sdk-python) (`a2a-t-sdk`, OpenAN) | A2A-T protocol, negotiation and model access | Apache-2.0 |
| `workflow-exec-engine` (OpenAN) | Workflow engine that runs PSOPs | Apache-2.0 |
| [A2A Python SDK](https://github.com/a2aproject/a2a-python) (`a2a-sdk`) | A2A types and client | Apache-2.0 |
| [TOSSI ANAF Registry](https://github.com/TOSSI-Foundation/tossi-anaf-registry) | Source of the Agent Cards | Apache-2.0 |
| [TOSSI ANAF](https://github.com/TOSSI-Foundation/TOSSI-ANAF) | The agents that run the workflow steps | Apache-2.0 |
