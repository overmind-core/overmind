import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic
from typing import TypedDict

from django.db import connection
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from overbae.models import ResearchAgent, ResearchWake
from overbae.services import (
    experiment_checkpoints,
    research,
    research_agent,
    research_team,
    research_telemetry,
)


@dataclass
class ActiveTurn:
    deadline: float
    observations: int = 0
    reschedule: bool = False


ACTIVE_TURN = ContextVar("research_active_turn", default=None)


class State(TypedDict):
    agent: str
    turn: str
    disposition: str


def load(state):
    return ResearchAgent.objects.select_related(
        "assignment__project", "assignment__created_by", "assignment__context"
    ).get(pk=state["agent"])


def observe(state):
    agent = load(state)
    if agent.state in research.TERMINAL or agent.assignment.state != "running":
        return {"disposition": "end"}
    generation = (
        ResearchWake.objects.filter(assignment_id=agent.assignment_id)
        .values_list("generation", flat=True)
        .first()
        or 0
    )
    prepared = research_agent.prepare(agent)
    ResearchAgent.objects.filter(pk=agent.pk, lease=agent.lease).update(
        observed_generation=generation
    )
    if not prepared:
        return {"disposition": "wait"}
    active = ACTIVE_TURN.get()
    if active is not None:
        active.observations += 1
        # Leave 150 seconds for one provider request inside the 220-second worker limit.
        if monotonic() >= active.deadline or active.observations > 32:
            active.reschedule = True
            return {"disposition": "wait"}
    pending = research_team.pending_tools(agent).exists()
    return {"turn": str(uuid.uuid4()), "disposition": "tools" if pending else "think"}


def think(state):
    research_agent.think(load(state), state["turn"])
    agent = load(state)
    pending = research_team.pending_tools(agent).exists()
    active = ACTIVE_TURN.get()
    if pending and active is not None and monotonic() >= active.deadline:
        active.reschedule = True
        return {"disposition": "wait"}
    return {"disposition": "tools" if pending else "wait"}


def tools(state):
    # A retained model response can contain several ordered tool calls. They are
    # admitted by their original IDs, including after a checkpoint replay.
    agent = load(state)
    if agent.assignment.state == "running" and agent.state not in research.TERMINAL:
        research_agent.run_tools(agent)
    return {}


def wait(state):
    interrupt({"agent": state["agent"], "reason": "research_observation"})
    return {}


def graph(checkpointer):
    builder = StateGraph(State)
    builder.add_node("observe", observe)
    builder.add_node("think", think)
    builder.add_node("tools", tools)
    builder.add_node("wait", wait)
    builder.add_edge(START, "observe")
    builder.add_conditional_edges(
        "observe",
        lambda state: state["disposition"],
        {"think": "think", "tools": "tools", "wait": "wait", "end": END},
    )
    builder.add_conditional_edges(
        "think", lambda state: state["disposition"], {"tools": "tools", "wait": "wait"}
    )
    builder.add_edge("tools", "observe")
    builder.add_edge("wait", "observe")
    return builder.compile(checkpointer=checkpointer)


def advance(identifier):
    lock = int(uuid.UUID(str(identifier))) % (2**63 - 1)
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [lock])
        if not cursor.fetchone()[0]:
            return
    agent = None
    active = ActiveTurn(deadline=monotonic() + 60)
    token = ACTIVE_TURN.set(active)
    try:
        agent = research_agent.lease(identifier)
        if agent is None:
            return
        with experiment_checkpoints.store() as checkpointer:
            workflow = graph(checkpointer)
            config = {
                "configurable": {"thread_id": f"research:{identifier}"},
                "recursion_limit": 256,
            }
            snapshot = workflow.get_state(config)
            value = (
                Command(resume=True)
                if snapshot.interrupts
                else None
                if snapshot.next
                else {"agent": str(identifier), "turn": "", "disposition": "observe"}
            )
            with research_telemetry.span("research.turn", agent.assignment, agent=agent) as span:
                workflow.invoke(value, config, durability="sync")
                span.set_attribute("research.turn.observations", active.observations)
                span.set_attribute("research.turn.reschedule", active.reschedule)
    finally:
        ACTIVE_TURN.reset(token)
        if agent is not None:
            ResearchAgent.objects.filter(pk=agent.pk, lease=agent.lease).update(
                lease=None, lease_expires_at=None
            )
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [lock])
        if agent is not None:
            # A delivered wake can lose the advisory-lock race. Consumption is per
            # agent, so the owner releases its lease before guaranteeing continuation.
            from overbae.tasks.research import advance as schedule_advance

            agent.refresh_from_db()
            newer = ResearchWake.objects.filter(
                assignment_id=agent.assignment_id, generation__gt=agent.observed_generation
            ).exists()
            if (
                agent.state not in research.TERMINAL
                and agent.assignment.state == "running"
                and (active.reschedule or newer)
            ):
                schedule_advance.delay(str(identifier))
