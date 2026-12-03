# Tossi ANAF Orchestration

Intents and workflows across the TOSSI agents: an operator's intent becomes a plan of agent steps, run and followed to the end. Part of Tossi ANAF, the agent framework of TOSSI.

It runs as a container on the TOSSI platform: `./tossi install` in
[TOSSI-DEPLOY](https://github.com/TOSSI-Foundation/TOSSI-DEPLOY) deploys it with the NMS and the agents.

## Build

```bash
docker build -t tossi-anaf-orchestration:<version> .
```

## Tests

```bash
pip install -r requirements.txt
python -m pytest tests
```

## Licence

Apache-2.0, see [LICENSE](LICENSE) and [NOTICE](NOTICE).
