# Headless Hermes harness

The reference is [NousResearch/hermes-agent at 3b2f971133e4e011022ccf33dc6dc1c9050563d8](https://github.com/NousResearch/hermes-agent/tree/3b2f971133e4e011022ccf33dc6dc1c9050563d8). The extracted code retains the [upstream MIT license](LICENSE). The reference checkout is only needed to compare revisions.

## Source map

| Local code             | Pinned Hermes source                                                                                          | Host boundary                                                                                                                                                                                                                                                |
| ---------------------- | ------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `tool_round.py`        | `agent/message_sanitization.py` for deterministic IDs, coalescing, collision repair and provider IDs          | These helpers are copied. Each kept call has one durable pairing key.                                                                                                                                                                                        |
| `tool_round.py`        | `agent/turn_tool_validation.py`, `AIAgent._deduplicate_tool_calls` in `run_agent.py`                          | Native function calls are normalized before dispatch. Schema errors belong to the affected call. Duplicate JSON keys remain errors.                                                                                                                          |
| `conversation_loop.py` | `mini_swe_runner.py` (`run_task`, `_run_tool_calls`), `agent/turn_tool_round.py` and `agent/tool_executor.py` | The headless loop replaces the terminal runner with callbacks. Canonical persistence precedes effects. Sequential calls see their own results. A durable host can resume at a turn boundary.                                                                 |
| `stall_guards.py`      | `agent/tool_guardrails.py`, `before_call`, `after_call`, `_detect_identical_cycle`                            | The adapter counts matching requests and results across interleaved calls. Repeats warn at two observations. A fifth identical observation can block a further read of the same inputs. New results reset the count. The scheduler owns sleeping and waking. |

The session checklist in `todo.py` comes from the pinned `tools/todo_tool.py`. Each task restores its own last successful snapshot. Checklist edits guide the agent and never authorize work or satisfy an output obligation.

## Integration

The generic package depends on the standard library and JSON Schema. A provider passes one native response and usage to `receive`. The host's `persist` callback can reject the append before any tool runs. `execute` returns a JSON result, or `None` when dispatch must stop. `run_conversation` repeats until the final answer or a stop. `run_turn` runs the same code once for a durable scheduler.

Specialist iteration accounting follows `tools/delegate_tool.py` and `hermes_cli/config_defaults.py` at the pinned revision. Each child gets a separate iteration budget, defaulting to 250. The Overmind adapter persists that allowance across assignment revisions and applies any explicit objective limits to all agents together. The lead has no default call cap. PostgreSQL stores partial receipts and native completion events wake the owning episode.

Overmind supplies the catalogue, current project context, assignment authority, provider transport, receipts and wake policy from `overbae/services/agents`. The tool path persists calls before executing them. A plain text answer goes through the same evidence checks as an explicit finish. Headless calls and nested delegation join through a durable event wait after the current batch. Interactive leads can continue independent work or end their turn with a status. The next completion or user input signals the workflow. An episode deadline bounds that wait. The harness has no knowledge of any domain, project, agent role, database or workflow engine. The Hermes CLI, local shell, desktop, session database and provider credentials are outside this extraction.

Run `python -m pytest --noconftest tests/test_hermes_harness.py` for the isolated boundary. The agent assignment, provider tracing, decision recovery and orchestration journey tests exercise the host adapters.
