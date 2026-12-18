from overbae.core.errors import InputValidationError, SourceReadError
from overbae.services import otel_collector
from overbae.services.agent_specialties import SPECIALTIES
from overbae.services.platform_operations import (
    catalogue,
    connectors,
    context,
    discovery,
    evaluation_jobs,
    evaluations,
    graph,
    handoff,
    orchestration,
    partitions,
    preparation,
    procedures,
    records,
    resources,
    serving,
    telemetry,
    training,
    workload,
    workshop,
    workspaces,
)

DOMAIN_MODULES = {
    "observability": (telemetry, workload),
    "datasets": (partitions, preparation, workshop, connectors),
    "evaluations": (evaluations, evaluation_jobs),
    "training": (training,),
    "serving": (serving,),
    "orchestration": (orchestration, handoff, workspaces),
    "platform": (discovery, resources, records, catalogue, graph, procedures, context),
}

OPERATIONS = {}
DOMAINS = {}
for domain, modules in DOMAIN_MODULES.items():
    for module in modules:
        for operation in module.OPERATIONS:
            if operation.name in OPERATIONS:
                raise ValueError(f"Duplicate native operation {operation.name}")
            OPERATIONS[operation.name] = operation
            DOMAINS[operation.name] = domain

source_kinds = [kind for operation in OPERATIONS.values() for kind in operation.source_kinds]
if len(source_kinds) != len(set(source_kinds)):
    raise ValueError("Every source kind must have one native reader")


def execute(name, caller, parameters):
    operation = OPERATIONS.get(name)
    if operation is None:
        raise InputValidationError("Select an available operation")
    try:
        return operation.invoke(caller, parameters)
    except otel_collector.CollectorError as error:
        raise SourceReadError(str(error), retryable=error.retryable) from error


def descriptions(caller):
    return [op.describe() for op in OPERATIONS.values() if op.allowed(caller)]


def describe(name, caller):
    operation = OPERATIONS.get(name.strip().removeprefix("native:"))
    if operation is None or not operation.allowed(caller):
        if caller.task and caller.task.assignment_key:
            owners = [
                role.name
                for role in SPECIALTIES.values()
                if operation and role.can_write(operation.name)
            ]
            hint = f" Ask the lead for {', '.join(owners)}." if owners else ""
            raise InputValidationError(
                "Choose one available operation name. If the required tool is unavailable, report_missing_input to the lead now."
                + hint
            )
        raise InputValidationError(
            "Choose an available operation. Use one exact name per call and batch independent descriptions."
        )
    return {**operation.describe(), **operation.contract()}
