# Data Workshop agent

Upload data in the Console, open the dataset and choose **Transform data**. Supply an objective such as “I want to train a decision model on this data”. The agent reads the measured profile of the file, states the preparation, and the platform runs and checks it.

## Runtime boundary

The agent's loop runs on the platform, in `manage.py workshop_agent_worker`: one Temporal workflow per run of a task, each turn one streamed model request and one tool call. The transcript is saved after every turn, so a restarted worker continues it without asking the model or running a tool again.

Data for decision-model training is prepared from a transform spec: the target and its options, inputs and group keys as SQL expressions, excluded columns with a reason. The platform compiles the spec into a retained package, runs it in the platform sandbox, checks every label against the source and reports any input that gives the label away.

Code the agent writes runs in a network-blocked Modal sandbox started for the task and ended with it. It holds a Python kernel and the pinned inputs, read-only, under `/workspace/inputs`. A preparation a spec cannot state is written there as a package ZIP and published through the same platform sandbox path, first as a preview.

Kernel memory and working files do not outlive a task. What a task keeps is what it published.

## Interactive responses

The `present` tool reads a JSON document from the sandbox's working directory, with computed JSON tables and PNG, JPEG or WebP plots. `contract(topic=presentation)` returns the component catalog. Questions and choices submit `interaction: {message, component, values}` through `send_workshop_message` or the Console messages endpoint; the server checks the original question, project and dataset before it accepts an answer.

`frontend/src/components/datasets/workshop-ui-catalog.ts` defines the Zod catalog. Run `bun scripts/workshop-ui-catalog.ts` from `frontend/` after changing it; `check:workshop-ui` verifies the generated JSON.

## Local setup

The worker needs `MODAL_TOKEN_ID`, `MODAL_TOKEN_SECRET` and a model provider key. `WORKSHOP_AGENT_MODEL` overrides the model the registry assigns to the Workshop agent. Temporal is at `TEMPORAL_ADDRESS` (compose supplies `temporal:7233`).

```sh
docker compose --profile workshop-agent up -d workshop-agent
```

## Conversation

A task ends completed (a publication or an answer), blocked (it asked, or could not go on) or cancelled. A reply to a blocked task continues it; a message after a completed task starts a new one that is given the earlier conversation. Follow-up messages queue while a task works and can be edited, reordered or removed until the agent reads them.
