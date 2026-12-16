from uuid import uuid4

from django.db import transaction

from overbae.core.errors import InputValidationError
from overbae.models import ManagedAgent, Project
from overbae.services import (
    agent_icons,
    context_graph,
)
from overbae.services.agent_specialties import SPECIALTIES


@transaction.atomic
def install_specialists(project):
    Project.objects.lock(project.pk)
    agents = []
    for key, role in SPECIALTIES.items():
        agent, _ = ManagedAgent.objects.get_or_create(
            project=project,
            specialty=key,
            defaults={
                "request_key": str(uuid4()),
                "fingerprint": context_graph.fingerprint({"specialty": key}),
                "name": role.name,
                "icon": role.icon,
                "goal": role.instructions,
            },
        )
        if agent.goal != role.instructions:
            agent.goal = role.instructions
            agent.save(update_fields=["goal"])
        agents.append(agent)
    return agents


@transaction.atomic
def create(project, user, *, name, icon, goal, request_key):
    icon = agent_icons.validate_icon(icon)
    if not name.strip() or not goal.strip():
        raise InputValidationError("Supply an agent name and role")
    Project.objects.lock(project.pk)
    fingerprint = context_graph.fingerprint(dict(name=name, icon=icon, goal=goal, workflows=[]))
    existing = ManagedAgent.objects.filter(project=project, request_key=request_key).first()
    if existing:
        if existing.created_by_id != user.pk or existing.fingerprint != fingerprint:
            raise InputValidationError("This request key belongs to a different agent setup")
        return existing
    agent = ManagedAgent.objects.create(
        project=project,
        created_by=user,
        name=name,
        icon=icon,
        goal=goal,
        request_key=request_key,
        fingerprint=fingerprint,
    )
    return agent


def describe(agent):
    return dict(
        id=agent.pk,
        project=agent.project_id,
        name=agent.name,
        icon=agent.icon,
        goal=agent.goal,
        specialty=agent.specialty,
        enabled=agent.enabled,
        created_at=agent.created_at,
    )


@transaction.atomic
def configure(agent, user, *, enabled=None, name=None, icon=None, goal=None):
    agent = ManagedAgent.objects.select_for_update().get(pk=agent.pk)
    owner = agent.project.owner_id if agent.specialty else agent.created_by_id
    if owner != user.pk:
        raise InputValidationError("Only the bot owner can change its settings")
    if agent.specialty and goal is not None:
        raise InputValidationError("The platform defines this specialist’s remit")
    fields = {
        k: v
        for k, v in {"enabled": enabled, "name": name, "icon": icon, "goal": goal}.items()
        if v is not None
    }
    if not fields or any(not fields[k].strip() for k in ("name", "goal") if k in fields):
        raise InputValidationError("Supply a nonempty agent setting")
    if "icon" in fields:
        fields["icon"] = agent_icons.validate_icon(fields["icon"])
    for field, value in fields.items():
        setattr(agent, field, value)
    agent.save(update_fields=list(fields))
    return agent
