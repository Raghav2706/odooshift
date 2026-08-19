"""Pipeline stages: analyze, transform, validate, self-correct, report.

Each stage is a module with a single public entry point and no knowledge of the
HTTP layer, so the orchestrator can drive them from any caller.
"""
