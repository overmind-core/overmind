def payload(record, columns, editor):
    values = ", ".join(f"'{f.attname}', {record}.{editor.quote_name(f.column)}" for f in columns)
    return f"jsonb_build_object({values})"


def historical(data, names_sql):
    return f"coalesce((SELECT jsonb_object_agg(key, value) FROM jsonb_each({data}) WHERE key = ANY(ARRAY[{names_sql}]::text[])), '{{}}')"


def install_sources(apps, editor, sources, tracked):
    for model_name, kind, scope, fields in sources:
        model = apps.get_model("overbae", model_name)
        table = editor.quote_name(model._meta.db_table)
        names = set(fields.split())
        columns = [
            f
            for f in model._meta.concrete_fields
            if f.name in names
            or f.attname in names
            or (f.is_relation and f.related_model._meta.model_name in tracked)
        ]
        if not columns:
            continue
        parts = scope.split("__")
        if scope == "pk":
            project = "record.id"
        elif len(parts) == 1:
            project = f"record.{model._meta.get_field(scope).column}"
        else:
            source = model._meta.get_field(parts[0])
            parent = source.related_model
            joins = f"FROM {parent._meta.db_table} p0"
            for i, segment in enumerate(parts[1:-1]):
                field = parent._meta.get_field(segment)
                parent = field.related_model
                joins += f" JOIN {parent._meta.db_table} p{i + 1} ON p{i + 1}.{parent._meta.pk.column} = p{i}.{field.column}"
            project = (
                f"(SELECT p{len(parts) - 2}.{parent._meta.get_field(parts[-1]).column} {joins} "
                f"WHERE p0.{source.target_field.column} = record.{source.column})"
            )

        # Keep only small, public inventory metadata and FK locators in historical values.
        safe = {"state", "status", "mode", "row_index", "is_baseline", "step", "attempt"}
        if kind in {"dataset", "project", "model", "deployment", "capability"}:
            safe.update({"name", "label", "model_id"})
        names_sql = ", ".join(f"'{f.attname}'" for f in columns if f.is_relation or f.name in safe)

        function = "graph_change_" + model._meta.model_name
        # Only field names and digests leave the source table. Payloads can include final data.
        editor.execute(f"""
            CREATE FUNCTION {function}() RETURNS trigger LANGUAGE plpgsql AS $$
            DECLARE
                record {table};
                old_data jsonb;
                new_data jsonb;
                old_project uuid;
                new_project uuid;
                changed jsonb;
                ref text;
            BEGIN
                IF TG_OP <> 'INSERT' THEN
                    record := OLD;
                    old_data := {payload("OLD", columns, editor)};
                    old_project := {project};
                END IF;
                IF TG_OP <> 'DELETE' THEN
                    record := NEW;
                    new_data := {payload("NEW", columns, editor)};
                    new_project := {project};
                END IF;
                IF new_data IS NOT DISTINCT FROM old_data AND new_project IS NOT DISTINCT FROM old_project THEN
                    RETURN NULL;
                END IF;
                ref := '{kind}:' || record.{model._meta.pk.column}::text;
                SELECT jsonb_agg(key ORDER BY key) INTO changed
                FROM jsonb_object_keys(coalesce(new_data, old_data)) AS key
                WHERE new_data->key IS DISTINCT FROM old_data->key;
                IF old_project IS NOT NULL AND old_project IS DISTINCT FROM new_project
                   AND EXISTS (SELECT 1 FROM overbae_project WHERE id = old_project) THEN
                    INSERT INTO overbae_contextchange
                        (project_id, reference, operation, previous, revision, fields, before, after, observed_at)
                    VALUES (old_project, ref, 'deleted', encode(sha256(convert_to(old_data::text, 'UTF8')), 'hex'),
                            '', coalesce(changed, '[]'), {historical("old_data", names_sql)}, '{{}}', clock_timestamp());
                END IF;
                IF new_project IS NOT NULL THEN
                    INSERT INTO overbae_contextchange
                        (project_id, reference, operation, previous, revision, fields, before, after, observed_at)
                    VALUES (new_project, ref, CASE WHEN new_project IS DISTINCT FROM old_project THEN 'created' ELSE 'updated' END,
                        CASE WHEN new_project = old_project THEN encode(sha256(convert_to(old_data::text, 'UTF8')), 'hex') ELSE '' END,
                        encode(sha256(convert_to(new_data::text, 'UTF8')), 'hex'), coalesce(changed, '[]'), CASE WHEN old_project = new_project THEN {historical("old_data", names_sql)} ELSE '{{}}' END, {historical("new_data", names_sql)}, clock_timestamp());
                END IF;
                RETURN NULL;
            END $$;
            CREATE TRIGGER platform_graph_change AFTER INSERT OR UPDATE OR DELETE ON {table}
                FOR EACH ROW EXECUTE FUNCTION {function}();
        """)
