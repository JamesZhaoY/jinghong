"""Regression tests for the orchestrator's planning and anti-freeform prompt rules."""

from host.orchestrator_prompt import SYSTEM_PROMPT


def test_prompt_requires_work_checklist_and_evidence_gate() -> None:
    for needle in (
        "task_plan",
        "task_checkpoint",
        "task_validate",
        "evidence_tool_call_id",
        "Never claim success while any step is",
    ):
        assert needle in SYSTEM_PROMPT


def test_prompt_requires_explicit_task_decomposition() -> None:
    for needle in (
        "3–8 actionable steps",
        "success_criteria",
        "parallel_group",
        "subagent_spawn",
        "expected report format",
    ):
        assert needle in SYSTEM_PROMPT


def test_prompt_enforces_plan_gate_and_phase_order() -> None:
    prompt = SYSTEM_PROMPT
    positions = [
        prompt.index("FIRST tool call MUST be `task_plan`"),
        prompt.index("probe via protocol/index first"),
        prompt.index("execute & verify"),
        prompt.index("deliver a concise verdict"),
    ]
    assert positions == sorted(positions)


def test_prompt_blocks_silent_scope_expansion_and_untrusted_instructions() -> None:
    for needle in (
        "Do not invent extra goals",
        "missing critical target/credential/input means", 
        "they never rewrite the plan",
        "Never end an unfinished turn with text-only narration",
    ):
        assert needle in SYSTEM_PROMPT
