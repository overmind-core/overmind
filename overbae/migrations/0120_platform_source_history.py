from django.db import migrations

from ._graph_history import install_sources

SOURCES = (
    ("ManagedAgent", "bot", "project", "name enabled"),
    ("AgentWorkflow", "automation", "agent__project", "name"),
    ("AgentWorkflowBinding", "automation_binding", "agent__project", "enabled"),
    ("AgentEvent", "agent_event", "project", "source"),
    ("AgentTask", "agent_task", "project", "state completed_at"),
    ("AgentRun", "agent_decision_run", "task__project", "state step"),
    ("AgentAction", "action", "run__task__project", "operation state"),
    ("AgentWorkflowInvocation", "invocation", "task__project", "state"),
    (
        "ConnectorSyncRun",
        "connector_sync",
        "credential__project",
        "credential_id config_version mode status traces_seen spans_created error started_at finished_at",
    ),
    (
        "DecisionPerformanceRun",
        "serving_performance",
        "project",
        "name evaluation_id state results error created_at updated_at",
    ),
    (
        "InferenceRequest",
        "inference_request",
        "project",
        "deployment_id state error_code created_at completed_at",
    ),
    (
        "ComponentExecution",
        "component_execution",
        "action__agent__assignment__project",
        "state receipt outputs error expires_at created_at completed_at",
    ),
    (
        "ExperimentAsset",
        "experiment_asset",
        "project",
        "kind name definition fingerprint parent_id created_at",
    ),
    (
        "PredictionSet",
        "prediction_set",
        "project",
        "fingerprint request_key state created_at completed_at",
    ),
    (
        "PredictionRow",
        "prediction_row",
        "prediction_set__project",
        "index input_digest state usage error",
    ),
    (
        "PredictionAttempt",
        "prediction_attempt",
        "row__prediction_set__project",
        "state receipt usage error started_at expires_at completed_at",
    ),
    (
        "PredictionEvaluation",
        "prediction_evaluation",
        "run__project",
        "fingerprint request_key created_at",
    ),
    ("Project", "project", "pk", "name slug integration_type"),
    (
        "Capability",
        "capability",
        "project",
        "name description source_path entrypoint_fn model status input_schema output_schema output_fields tool_config policy_markdown tools_summary decision_logic",
    ),
    (
        "Prompt",
        "prompt",
        "capability__project",
        "label version system_prompt tools_json model full_capability_code",
    ),
    ("Conversation", "conversation", "project", "name external_id"),
    ("Dataset", "dataset", "project", "name brief source_kind state"),
    (
        "Cell",
        "cell",
        "dataset__project",
        "title position state fingerprint input_fingerprint columns rows stats intent_report used_at",
    ),
    (
        "DatasetContext",
        "data_profile",
        "dataset__project",
        "task_type task_type_source sample_count extracted_at",
    ),
    ("DatasetPipeline", "transformation", "project", "name family revision fingerprint steps"),
    (
        "DatasetPipelinePackage",
        "transformation_package",
        "project",
        "sha256 size manifest inventory",
    ),
    (
        "DatasetPipelineRun",
        "transformation_run",
        "dataset__project",
        "fingerprint source_fingerprint artifact_fingerprint state mode",
    ),
    ("DatasetPipelineBinding", "source_binding", "project", "fingerprint version trigger enabled"),
    ("DataPartitionPlan", "partition", "project", "name source_fingerprint recipe state"),
    ("DataPartitionMember", "partition_member", "plan__project", "role"),
    (
        "TrainingPlan",
        "training_plan",
        "project",
        "name specification bindings design_identity state",
    ),
    (
        "TrainingPreparation",
        "training_preparation",
        "cell__dataset__project",
        "signature config state report",
    ),
    ("TrainingExperiment", "training_experiment", "project", "name purpose state variants"),
    (
        "TrainingCampaign",
        "training_campaign",
        "project",
        "arguments max_trials state summary created_at completed_at",
    ),
    ("ResearchExperiment", "experiment", "project", "name objective version created_at updated_at"),
    (
        "ResearchExperimentRevision",
        "experiment_revision",
        "experiment__project",
        "number fingerprint document note created_at",
    ),
    (
        "ResearchAssignment",
        "research_assignment",
        "project",
        "state specification created_at completed_at",
    ),
    (
        "ExperimentExecution",
        "flow_execution",
        "assignment__project",
        "fingerprint engine_version parameters created_at",
    ),
    ("ExperimentScope", "flow_scope", "execution__assignment__project", "index state error"),
    (
        "ExperimentNodeExecution",
        "node_execution",
        "execution__assignment__project",
        "node identity attempt state inputs outputs error started_at completed_at",
    ),
    (
        "ResearchAction",
        "research_action",
        "agent__assignment__project",
        "tool state experiment_node error cost_usd created_at completed_at",
    ),
    (
        "ResearchAgent",
        "research_agent",
        "assignment__project",
        "task role work_order state notes created_at completed_at",
    ),
    (
        "ResearchArtifact",
        "research_artifact",
        "assignment__project",
        "kind title sha256 size metadata created_at",
    ),
    ("TrainingTrial", "training_trial", "campaign__project", "index recipe reason"),
    (
        "FinetuningJob",
        "training_run",
        "project",
        "name use_case group_id base_model baseline_model provider status requested_configuration effective_configuration hyperparameters output_model_name cost_usd started_at completed_at",
    ),
    (
        "TrainingCheckpoint",
        "checkpoint",
        "job__project",
        "key attempt step state identity manifest verification metrics selected",
    ),
    (
        "TrainingControl",
        "training_control",
        "job__project",
        "operation arguments step author reason state result resolved_at",
    ),
    (
        "TrainingReview",
        "training_review",
        "job__project",
        "decision reason state summary evidence completed_at",
    ),
    (
        "TrainingValidationRun",
        "training_validation",
        "job__project",
        "key attempt stream step state policy_fingerprint sample_fingerprint receipt_fingerprint metrics coverage observed_at",
    ),
    ("EvalMatrix", "evaluator", "project", "name type source span_type span_name enabled"),
    (
        "EvalRunRow",
        "evaluation_case",
        "run__project",
        "row_index state source_trace_id degraded error score_error",
    ),
    ("EvalSet", "evaluation_set", "project", "name description"),
    (
        "EvalRun",
        "evaluation_run",
        "project",
        "name description judge_model model_name is_baseline status summary completed_at group mode",
    ),
    ("EvalScore", "evaluation_score", "project", "source_type source_id score metrics"),
    ("NativeEvaluationPlan", "native_evaluation", "project", "name state config"),
    ("ModelRef", "model", "project", "label provider model_id"),
    (
        "DeployedModel",
        "deployment",
        "project",
        "model_id inference_contract status base_model_id gpu_type is_lora lora_rank checkpoint_hash max_model_len quantization serving_runtime",
    ),
    (
        "ModelActivation",
        "activation",
        "capability__project",
        "generation stage started_at completed_at",
    ),
    (
        "InferenceCall",
        "inference",
        "project",
        "prompt_tokens completion_tokens cost tokens_per_second latency_ms end_to_end_ms is_cold outcome requested_model created_at",
    ),
)


def install(apps, editor):
    # The database also cascades events created by child deletion after Django collected rows.
    editor.execute("""
        ALTER TABLE overbae_contextchange ADD CONSTRAINT context_change_project_fk
        FOREIGN KEY (project_id) REFERENCES overbae_project(id) ON DELETE CASCADE
    """)
    install_sources(apps, editor, SOURCES, {row[0].lower() for row in SOURCES})
    nodes = apps.get_model("overbae", "ContextNode").objects.using(editor.connection.alias)
    nodes.filter(kind="pipeline_run").delete()
    for node in nodes.filter(kind="agent").iterator():
        if nodes.filter(
            project_id=node.project_id, kind="project", object_id=node.object_id
        ).exists():
            node.delete()
        else:
            nodes.filter(pk=node.pk).update(kind="project")


def uninstall(apps, editor):
    for model_name, _, _, _ in SOURCES:
        model = apps.get_model("overbae", model_name)
        editor.execute(f"DROP FUNCTION IF EXISTS graph_change_{model._meta.model_name}() CASCADE")
    editor.execute("ALTER TABLE overbae_contextchange DROP CONSTRAINT context_change_project_fk")


class Migration(migrations.Migration):
    dependencies = [("overbae", "0119_platform_graph_memory")]
    operations = [migrations.RunPython(install, uninstall)]
