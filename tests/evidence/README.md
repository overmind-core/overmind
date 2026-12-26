# Local verification artifacts

Keep generated receipts, screenshots, model probes and one-off replay scripts in
this ignored directory or `scratch/`. They are not application code or automated
regression fixtures. Put executable regressions in `tests/test_*.py`,
`tests/journeys/`, or the frontend test suite; required data belongs in
`tests/fixtures/`.

Run `make test`, `make test-journeys`, `bun run --cwd frontend test`, and
`make -C overmind test` for the maintained regression suites. Tests fake external
providers; passing them does not establish live GPU performance or model quality.
