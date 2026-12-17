## Summary

<!-- First the problem, in one to three sentences: what is wrong or missing, and for whom.
     Then what this PR does to solve it, in one or two sentences. -->

<!-- One row per change. Short phrases, not sentences. Put measured numbers in
     Before and After when you have them. Link the issue in Why if there is one. -->

| What | Before | After | Why |
| ---- | ------ | ----- | --- |
|      |        |       |     |

## Decisions

<!-- Every choice a reviewer could question. One bullet each. -->

-

## Assumptions

<!-- Every fact the change rests on that you did not verify. One bullet each. -->

-

## Verification

<!-- The commands you actually ran, with their outcome. Say plainly if you skipped
     the suite because the change was self-evident. -->

```
```

## Screenshots

<!-- UI changes only: before / after. -->

## Completeness

<!-- CI cannot catch these. Tick what applied and say n/a for the rest — say which,
     don't leave a box blank. Details: the pr-etiquette skill. -->

- [ ] **MCP** — classify (MCP-ready / CLI-guided / frontend-only / out of scope); catalog, contracts, tools, prompts, resources, `tests/test_mcp_*.py`
- [ ] **Blast radius** — `seed_jobs`, `seed_demo`, generated OpenAPI client
- [ ] **Docs** — `overmind-core/docs` PR opened and linked, if user-visible behaviour changed
- [ ] **Agent instructions** — searched `rg -n '<changed name>' AGENTS.md CONTRIBUTING.md DESIGN.md .agents/ overmind/skills/`; each stale line updated or deleted in this PR, not appended to

## Checklist

- [ ] The old path is deleted, not left standing beside the new one
- [ ] Tests cover the change, or the reason they don't is stated above
- [ ] Model changes: rebased on `main`, migration regenerated on top, `make check-migrations` passes
- [ ] UI changes pass `bun run check:all` and were checked in the browser
