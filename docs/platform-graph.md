# Platform graph and evidence memory

The graph identifies records within one Overmind project. An empty dataset, a configured connector and an unused model are discoverable from their source tables. Overmind and its specialists use the same native operations exposed through local MCP. The worker never starts an agent task, evaluation or training job to populate the graph.

## Read the graph

Call `read_project_operation` with an explicit MCP project ID.

| Operation                    | Parameters                                                                     | Result                                                                                                                                                            |
| ---------------------------- | ------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `inspect_platform_inventory` | Omit `kind` to discover sources. Set it to a returned kind to page the source. | Source identities, total matching records, journal installation time and oldest pending change for relational sources. Telemetry entries give the collector read. |
| `traverse_platform_graph`    | `reference`, optional `kind`, `relationship`, `direction`, `limit`, `cursor`   | Directed relationships and evidence. Follow the cursor even when a filtered collector page has zero matching edges.                                               |
| `inspect_graph_memory`       | `reference`, `view` of `history` or `interpretations`, `offset`, `limit`       | Committed changes or authored claims with citations and review status.                                                                                            |
| `resolve_resource`           | `reference`                                                                    | A bounded, purpose-scoped view of a relational record. For a record's graph fingerprint use `inspect_context_graph` with that reference as its root.              |

A cell exposes recorded schema fields through `kind=schema_field`. An evaluation run exposes the evaluator definitions frozen at launch through `kind=evaluator_revision`. Each member carries the fingerprint of its source entry and a reverse edge to that exact parent. Exact record reads and resource resolution expose a typed `manifest_read` for those members. A cell is a dataset version. Mixed relationship pages use the available space for both relational and manifest evidence.

For a dataset version, start at `cell:<id>` and request incoming edges of kind `evaluation_run`. Each participant run has its own case rows, model reference when recorded, and scores. Follow its incoming `evaluation_case` edges, then follow each case's outgoing `score` edge. A case with no score, a score record with a null value and a recorded zero represent different outcomes. A case with a recorded source trace exposes a `derived_from` edge in both directions. A provider route name alone cannot identify a deployed checkpoint.

For telemetry, start at `project:<id>` with `kind=trace` or `kind=signal_event`. An observed span uses the trace and span ID together. Follow its `requested_model` and `served_model` relationships to see the available evidence. A signal with a trace ID points to that trace, even if the trace has subsequently aged out. Collector pages reflect the currently retained inventory. Concurrent ingestion can move an offset between reads.

## Source changes and projection

The source registry in `overbae/services/context_graph.py` defines relational identity, project ownership, selected facts and links. Database triggers journal a source change in the same transaction as the write. This covers bulk updates and rolls back with the source operation. A no-op produces no revision. The journal saves digests, changed field names, selected inventory metadata and foreign-key locators. Large bodies stay in their source stores. Historical values are exposed only when the current subject and relevant endpoints permit the read. Erased project data cascades out of the journal.

The Celery `project_changes` task claims a bounded batch of pending rows, coalesces them by subject, updates the graph from current source records and acknowledges exactly the claimed events in the same transaction. Re-delivery can safely project current state again. Readers can also reconcile directly from the source. On an existing project the first inventory includes pre-existing entities. Its journal begins at migration installation. The journal timestamp records database observation time. It does not assert when an external fact became true.

A new relational source needs a source declaration, a migration installing the corresponding journal trigger, and a test of its tenant boundary and lineage. External source adapters must state their retention, paging and evidence semantics. The collector currently supports live traversal. It has no durable change journal.

## Authored interpretations

Call `publish_graph_interpretation` with a subject, claim, limitations, request key and evidence. Each citation contains a reference and exact graph fingerprint. The subject must be cited. To make a historical claim about a frozen observation, include its context snapshot ID in the citation. Current-state citations require review when the source changes, including when it changes back. Pinned citations retain their historical meaning. Current visibility governs both forms.

A project member or authorized specialist can publish a claim. Native publication retains the originating action. The same request key replays the original publication. A correction can cite updated evidence and supply `supersedes` with the author's previous interpretation ID. Independent interpretations coexist. Publishing an interpretation never changes a measured score or an observed relationship.

### Revisions of derived evidence

An evaluation set exposes a `criteria_fingerprint` for its effective grading definition. Explicit criteria, including an empty list, take precedence over enabled linked evaluators. A participant run has its own digest for the matrix recorded at launch. A case’s `score_reference` identifies the matching score for that participant and dataset row. Cite the score itself when making a claim about its numeric value.

A committed change to an effective dependency records an `invalidated` event on the owning subject. Its field names identify the affected evidence. The worker resolves the new value from the source. These events carry no before or after digest. A `reindex` event requests an upgrade of an existing projection. Coverage for grading-definition and score-binding changes begins with migration 0124. Restoring the same content restores its fingerprint. An earlier live claim still requires review after the intervening change.
