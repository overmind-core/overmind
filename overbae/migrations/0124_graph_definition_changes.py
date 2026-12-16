from importlib import import_module

from django.db import migrations

from ._graph_history import install_sources


def replace_sources(apps, editor, *, expanded):
    original = import_module("overbae.migrations.0120_platform_source_history").SOURCES
    additions = {"EvalSet": " criteria", "EvalRun": " matrix"}
    selected = []
    for model, kind, scope, fields in original:
        if model in additions:
            editor.execute(f"DROP FUNCTION graph_change_{model.lower()}() CASCADE")
            selected.append((model, kind, scope, fields + (additions[model] if expanded else "")))
    install_sources(apps, editor, selected, {entry[0].lower() for entry in original})


def install(apps, editor):
    replace_sources(apps, editor, expanded=True)
    editor.execute("""
        CREATE FUNCTION graph_suite_dependency(ids uuid[]) RETURNS void LANGUAGE sql AS $$
            INSERT INTO overbae_contextchange
                (project_id, reference, operation, previous, revision, fields, before, after, observed_at)
            SELECT s.project_id, 'evaluation_set:' || s.id, 'invalidated', '', '',
                   '["matrix"]'::jsonb, '{}'::jsonb, '{}'::jsonb, clock_timestamp()
            FROM overbae_evalset s
            WHERE s.id = ANY(ids) AND s.criteria IS NULL ORDER BY s.id FOR UPDATE OF s
        $$;

        CREATE FUNCTION graph_evaluator_membership() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE owners uuid[] := '{}';
        BEGIN
            IF TG_OP = 'UPDATE' AND
               (OLD.evalset_id, OLD.evalmatrix_id) = (NEW.evalset_id, NEW.evalmatrix_id)
            THEN RETURN NULL; END IF;
            IF TG_OP <> 'INSERT' AND EXISTS (
                SELECT 1 FROM eval_matrix WHERE id = OLD.evalmatrix_id AND enabled
            ) THEN owners := array_append(owners, OLD.evalset_id); END IF;
            IF TG_OP <> 'DELETE' AND EXISTS (
                SELECT 1 FROM eval_matrix WHERE id = NEW.evalmatrix_id AND enabled
            ) THEN owners := array_append(owners, NEW.evalset_id); END IF;
            PERFORM graph_suite_dependency(owners);
            RETURN NULL;
        END $$;

        CREATE FUNCTION graph_linked_evaluator() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM graph_suite_dependency(ARRAY(
                SELECT evalset_id FROM overbae_evalset_rows WHERE evalmatrix_id = NEW.id
            ));
            RETURN NULL;
        END $$;

        CREATE FUNCTION graph_case_dependency(run_uuid uuid, source_project uuid, locator text)
        RETURNS void LANGUAGE sql AS $$
            INSERT INTO overbae_contextchange
                (project_id, reference, operation, previous, revision, fields, before, after, observed_at)
            SELECT r.project_id, 'evaluation_case:' || c.id, 'invalidated', '', '',
                   '["score_reference"]'::jsonb, '{}'::jsonb, '{}'::jsonb, clock_timestamp()
            FROM overbae_evalrunrow c JOIN overbae_evalrun r ON r.id = c.run_id
            WHERE r.id = run_uuid AND r.project_id = source_project
                AND c.row_index = CASE WHEN split_part(locator, ':', 2) ~ '^[0-9]{1,10}$'
                    THEN split_part(locator, ':', 2)::bigint END
                AND (r.cell_id::text || ':' || c.row_index::text) = locator
            ORDER BY c.id FOR UPDATE OF c
        $$;

        CREATE FUNCTION graph_score_binding() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE' AND
                (OLD.project_id, OLD.run_id, OLD.source_type, OLD.source_id)
                IS NOT DISTINCT FROM (NEW.project_id, NEW.run_id, NEW.source_type, NEW.source_id)
            THEN RETURN NULL; END IF;
            IF TG_OP <> 'INSERT' AND OLD.source_type = 'dataset_row' THEN
                PERFORM graph_case_dependency(OLD.run_id, OLD.project_id, OLD.source_id);
            END IF;
            IF TG_OP <> 'DELETE' AND NEW.source_type = 'dataset_row' THEN
                PERFORM graph_case_dependency(NEW.run_id, NEW.project_id, NEW.source_id);
            END IF;
            RETURN NULL;
        END $$;

        CREATE FUNCTION graph_run_case_bindings() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO overbae_contextchange
                (project_id, reference, operation, previous, revision, fields, before, after, observed_at)
            SELECT NEW.project_id, 'evaluation_case:' || c.id, 'invalidated', '', '',
                   '["score_reference"]'::jsonb, '{}'::jsonb, '{}'::jsonb, clock_timestamp()
            FROM overbae_evalrunrow c
            WHERE c.run_id = NEW.id AND EXISTS (
                SELECT 1 FROM eval_score s WHERE s.project_id = NEW.project_id AND s.run_id = NEW.id
                AND s.source_type = 'dataset_row' AND s.source_id IN (
                    OLD.cell_id::text || ':' || c.row_index::text,
                    NEW.cell_id::text || ':' || c.row_index::text))
            ORDER BY c.id FOR UPDATE OF c;
            RETURN NULL;
        END $$;

        CREATE TRIGGER graph_score_binding AFTER INSERT OR UPDATE OR DELETE ON eval_score
            FOR EACH ROW EXECUTE FUNCTION graph_score_binding();
        CREATE TRIGGER graph_run_case_bindings AFTER UPDATE OF cell_id ON overbae_evalrun
            FOR EACH ROW WHEN (OLD.cell_id IS DISTINCT FROM NEW.cell_id)
            EXECUTE FUNCTION graph_run_case_bindings();

        CREATE TRIGGER graph_linked_evaluator AFTER UPDATE ON eval_matrix FOR EACH ROW
        WHEN ((OLD.enabled OR NEW.enabled) AND
            (OLD.name, OLD.type, OLD.source, OLD.span_type, OLD.span_name, OLD.enabled)
            IS DISTINCT FROM
            (NEW.name, NEW.type, NEW.source, NEW.span_type, NEW.span_name, NEW.enabled))
        EXECUTE FUNCTION graph_linked_evaluator();

        CREATE TRIGGER graph_evaluator_membership AFTER INSERT OR UPDATE OR DELETE
        ON overbae_evalset_rows FOR EACH ROW EXECUTE FUNCTION graph_evaluator_membership();

        INSERT INTO overbae_contextchange
            (project_id, reference, operation, previous, revision, fields, before, after, observed_at)
        SELECT project_id, kind || ':' || object_id, 'reindex', '', '',
               '[]'::jsonb, '{}'::jsonb, '{}'::jsonb, clock_timestamp()
        FROM overbae_contextnode WHERE kind IN ('evaluation_run','evaluation_case','evaluation_set');
    """)


def uninstall(apps, editor):
    editor.execute("""
        DROP FUNCTION graph_run_case_bindings() CASCADE;
        DROP FUNCTION graph_score_binding() CASCADE;
        DROP FUNCTION graph_case_dependency(uuid,uuid,text);
        DROP FUNCTION graph_linked_evaluator() CASCADE;
        DROP FUNCTION graph_evaluator_membership() CASCADE;
        DROP FUNCTION graph_suite_dependency(uuid[]);
    """)
    replace_sources(apps, editor, expanded=False)


class Migration(migrations.Migration):
    dependencies = [("overbae", "0123_graph_interpretation_authorship")]
    operations = [migrations.RunPython(install, uninstall)]
