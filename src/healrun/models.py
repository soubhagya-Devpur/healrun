"""Pydantic models shared by the loader, runner, healer, oracle and benchmark.

Defining the data contracts in one place keeps validation rules (and their error
messages) identical everywhere a workflow, proposal or result crosses a boundary.
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Action(StrEnum):
    """A browser action a single workflow step can perform."""

    FILL = "fill"
    CLICK = "click"
    SELECT = "select"
    EXPECT_TEXT = "expect_text"
    EXPECT_URL_CONTAINS = "expect_url_contains"

    @property
    def is_assertion(self) -> bool:
        """Assertions describe expected outcomes and must never be healed."""
        return self in {Action.EXPECT_TEXT, Action.EXPECT_URL_CONTAINS}

    @property
    def requires_value(self) -> bool:
        """Only ``click`` does not take a value."""
        return self is not Action.CLICK


class FailureClass(StrEnum):
    """Taxonomy applied to a failed step before deciding whether to heal."""

    NOT_FOUND = "NOT_FOUND"
    AMBIGUOUS = "AMBIGUOUS"
    NOT_ACTIONABLE = "NOT_ACTIONABLE"
    TIMEOUT = "TIMEOUT"
    ASSERTION_FAILED = "ASSERTION_FAILED"
    OTHER = "OTHER"

    @property
    def healable(self) -> bool:
        """Every failure except an assertion may be handed to the healer."""
        return self is not FailureClass.ASSERTION_FAILED


class StepStatus(StrEnum):
    OK = "ok"
    HEALED = "healed"
    FAILED = "failed"


class RunStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"


class HealSource(StrEnum):
    LLM = "llm"
    CACHE = "cache"


class HealCorrectness(StrEnum):
    """Oracle verdict for a heal, based on the ground-truth ``data-gt`` id."""

    CORRECT = "correct"
    WRONG_ELEMENT = "wrong_element"
    UNKNOWN = "unknown"


class DecoyClass(StrEnum):
    """How distinguishable a selected decoy is from its real counterpart."""

    VISIBLE_CLUE = "visible_clue"
    CONTEXT_CLUE = "context_clue"
    CLONE = "clone"


class Step(BaseModel):
    """One step of a workflow as written in YAML."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9_.:-]+$")
    intent: str = Field(min_length=1)
    action: Action
    selector: str = Field(min_length=1)
    value: str | None = None
    timeout_ms: int = Field(default=3000, ge=100, le=120_000)

    @model_validator(mode="after")
    def _value_matches_action(self) -> Step:
        if self.action.requires_value and self.value is None:
            raise ValueError(f"step {self.id!r}: action {self.action.value!r} requires a value")
        if not self.action.requires_value and self.value is not None:
            raise ValueError(
                f"step {self.id!r}: action {self.action.value!r} does not take a value"
            )
        return self


class Workflow(BaseModel):
    """A named, ordered list of steps plus the site it runs against."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    base_url: str = Field(min_length=1)
    steps: list[Step] = Field(min_length=1)

    @field_validator("steps")
    @classmethod
    def _step_ids_are_unique(cls, steps: list[Step]) -> list[Step]:
        seen: set[str] = set()
        duplicates: list[str] = []
        for step in steps:
            if step.id in seen:
                duplicates.append(step.id)
            seen.add(step.id)
        if duplicates:
            raise ValueError(f"duplicate step ids: {sorted(set(duplicates))}")
        return steps

    @property
    def step_ids(self) -> list[str]:
        return [step.id for step in self.steps]


class Candidate(BaseModel):
    """One interactive element offered to the LLM, addressed by its ``eid``."""

    model_config = ConfigDict(extra="forbid")

    eid: int = Field(ge=0)
    tag: str
    selector: str = Field(min_length=1)
    text: str = ""
    attrs: dict[str, str] = Field(default_factory=dict)
    context: str = ""
    visible: bool = True


class FailureContext(BaseModel):
    """Everything captured about a failure, plus the trimmed snapshot for the LLM."""

    model_config = ConfigDict(extra="forbid")

    step_id: str
    intent: str
    action: Action
    failed_selector: str
    failure_class: FailureClass
    error_class: str
    error_message: str
    url: str
    page_signature: str
    screenshot_path: str | None = None
    candidates: list[Candidate] = Field(default_factory=list)
    snapshot: str = ""


class HealRequest(BaseModel):
    """The part of a FailureContext the healer shows to the LLM."""

    model_config = ConfigDict(extra="forbid")

    step_id: str
    intent: str
    action: Action
    failed_selector: str
    failure_class: FailureClass
    url: str
    page_signature: str = ""
    attempt: int = 1
    candidates: list[Candidate] = Field(default_factory=list)


class HealProposal(BaseModel):
    """Exactly the JSON object the LLM is asked to return."""

    model_config = ConfigDict(extra="ignore")

    eid: int | None = Field(default=None, ge=0)
    selector: str = ""
    confidence: float = Field(ge=0.0, le=1.0)
    reason: str = ""

    @property
    def has_target(self) -> bool:
        """False when the model explicitly said no candidate matches."""
        return self.eid is not None or bool(self.selector.strip())


class RejectedProposal(BaseModel):
    """A proposal that failed a validation gate, with the exact reason."""

    model_config = ConfigDict(extra="forbid")

    attempt: int = Field(ge=1)
    reason: str
    raw_output: str | None = None
    proposal: HealProposal | None = None


class HealEvent(BaseModel):
    """One heal that was applied to a step, plus how it was judged."""

    model_config = ConfigDict(extra="forbid")

    step_id: str
    source: HealSource
    original_selector: str
    healed_selector: str
    proposal: HealProposal | None = None
    confidence: float | None = None
    reason: str = ""
    rejected: list[RejectedProposal] = Field(default_factory=list)
    llm_latency_ms: float = 0.0
    correctness: HealCorrectness = HealCorrectness.UNKNOWN
    expected_gt: str | None = None
    actual_gt: str | None = None
    decoy_class: DecoyClass | None = None


class StepResult(BaseModel):
    """Outcome of one executed step."""

    model_config = ConfigDict(extra="forbid")

    step_id: str
    action: Action
    status: StepStatus
    selector_used: str
    latency_ms: float = 0.0
    failure_class: FailureClass | None = None
    error: str | None = None
    heal: HealEvent | None = None
    rejections: list[RejectedProposal] = Field(default_factory=list)
    llm_calls: int = 0
    resolved_gt: str | None = None


class RunResult(BaseModel):
    """Outcome of a whole workflow run."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    workflow: str
    status: RunStatus
    steps: list[StepResult] = Field(default_factory=list)
    total_latency_ms: float = 0.0
    llm_latency_ms: float = 0.0
    llm_calls: int = 0
    silent_pass: bool = False
    mutation: str | None = None
    failure_class: FailureClass | None = None

    @property
    def heals(self) -> list[HealEvent]:
        return [s.heal for s in self.steps if s.heal is not None]

    @property
    def failed_step(self) -> StepResult | None:
        for step in self.steps:
            if step.status is StepStatus.FAILED:
                return step
        return None
