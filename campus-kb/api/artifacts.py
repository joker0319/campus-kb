"""多 Agent 产物契约：按产物名用 pydantic 校验关键字段。

为什么需要：Agent 之间只靠「产物名 + 字段」交换信息（intent / safety.* / evidence /
draft / review / reply / plan / revision / figures）。以前产物是裸 dict，写错键名或
丢字段要等下游取用时才炸，报错点离源头很远。这里给每类产物定义最小契约：

- 必填字段缺失或类型不对 → 任务当场失败（`_execute` 捕获后按失败处理并自动重试），
  错误信息直接指出「哪个产物、哪个字段」；
- 只约束下游真正依赖的关键字段，其余字段原样保留（`extra="allow"`），
  不阻碍流程往后加字段；
- 未登记的产物名（如 `revisionError`）不拦，保持向后兼容。

契约校验是可选注入的：`TaskBoard(artifact_validator=validate_artifacts)`，
通用的 agent_runtime 默认不校验，避免把业务契约耦合进调度内核。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

INTENT_KINDS = ("rules", "archive", "review", "write", "plan", "topics", "chat")


class ArtifactContractError(ValueError):
    """Agent 产出的产物不符合声明的契约。"""


class _Artifact(BaseModel):
    # 只校验声明字段，允许携带更多业务字段，避免后续加字段就要改契约
    model_config = ConfigDict(extra="allow")


class IntentArtifact(_Artifact):
    """理解 Agent 的 intent 产物。"""

    kind: Literal["rules", "archive", "review", "write", "plan", "topics", "chat"]
    label: str
    reason: str
    confidence: float = 1.0
    params: dict[str, Any] = Field(default_factory=dict)
    followup: bool = False


class SafetyArtifact(_Artifact):
    """安全审查产物（safety.input / safety.output）。"""

    blocked: bool
    hits: list[dict[str, Any]] = Field(default_factory=list)


class EvidenceArtifact(_Artifact):
    """上下文 Agent 的 evidence 产物。"""

    structured: dict[str, Any]
    text: str = ""
    kind: str = ""
    taskKind: str = ""


class MaterialArtifact(_Artifact):
    """上下文 Agent 的写作素材产物：成稿 Agent 据此写作，不再重复检索。"""

    topic: str = ""
    blocks: list[dict[str, Any]] = Field(default_factory=list)
    ruleItems: list[dict[str, Any]] = Field(default_factory=list)
    meta: dict[str, Any] = Field(default_factory=dict)


class DraftArtifact(_Artifact):
    """成稿 Agent 的 draft 产物：下游回复、修订与验收依赖 article / markdown / review。"""

    article: dict[str, Any]
    markdown: str
    review: dict[str, Any] = Field(default_factory=dict)
    topic: str = ""


class ReviewArtifact(_Artifact):
    """质检 Agent 的 review 产物：至少要有 counts。"""

    counts: dict[str, Any]
    findings: list[dict[str, Any]] = Field(default_factory=list)
    items: list[dict[str, Any]] = Field(default_factory=list)


class ReplyArtifact(_Artifact):
    """回复 Agent 的 reply 产物。"""

    answer: str
    kind: str = ""


class PlanArtifact(_Artifact):
    """策划产物：markdown 必填。"""

    markdown: str
    title: str = ""
    kind: str = ""


class RevisionArtifact(_Artifact):
    """自动修订记录：修订前后的检查计数与修订指令。"""

    before: dict[str, Any] = Field(default_factory=dict)
    after: dict[str, Any] = Field(default_factory=dict)
    instruction: str = ""


ARTIFACT_MODELS: dict[str, type[BaseModel]] = {
    "intent": IntentArtifact,
    "safety.input": SafetyArtifact,
    "safety.output": SafetyArtifact,
    "evidence": EvidenceArtifact,
    "material": MaterialArtifact,
    "draft": DraftArtifact,
    "review": ReviewArtifact,
    "reply": ReplyArtifact,
    "plan": PlanArtifact,
    "revision": RevisionArtifact,
}


def _short_error(name: str, exc: ValidationError) -> str:
    """把 pydantic 的校验错误压成一行人话，便于直接显示在任务失败原因里。"""
    parts: list[str] = []
    for err in exc.errors()[:3]:
        loc = ".".join(str(x) for x in err.get("loc", ())) or "(根)"
        msg = str(err.get("msg") or "校验失败")
        parts.append(f"{loc}：{msg}")
    return f"产物 {name} 不符合契约（" + "；".join(parts) + "）"


def validate_artifacts(artifacts: dict[str, Any] | None) -> None:
    """按产物名校验一次 Agent 的全部产物；不符合契约时抛 ArtifactContractError。"""
    for name, value in (artifacts or {}).items():
        model = ARTIFACT_MODELS.get(name)
        if model is not None:
            try:
                model.model_validate(value)
            except ValidationError as exc:
                raise ArtifactContractError(_short_error(name, exc)) from exc
            continue
        if name == "figures":
            if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
                raise ArtifactContractError("产物 figures 不符合契约：必须是对象列表")
        elif name == "revisionError":
            if not isinstance(value, str):
                raise ArtifactContractError("产物 revisionError 不符合契约：必须是字符串")


__all__ = [
    "ARTIFACT_MODELS",
    "ArtifactContractError",
    "validate_artifacts",
]
