# PLATE unreleased fragments

This directory holds release-note fragments not yet tied to a versioned release.

Every Feature and Hardening PR needs a fragment under `.agentic/releases/unreleased/<slug>.json`
(see PLATE fragment contract in upstream `akasper/plate` / `docs` and `AGENTS.md`). At release cut, fragments
aggregate into `.agentic/releases/vX.Y.Z/`.

This starter file was seeded by `gh plate import-payload` so adoption readiness
(`core_ready`) can see a valid `.agentic/releases/unreleased/` layout.
