from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ActionExecutorEnum(StrEnum):
    DP_ISSUE = "dpIssue"
    DELAY = "delay"
    RULE_ENABLE = "ruleEnable"
    RULE_DISABLE = "ruleDisable"
    RULE_TRIGGER = "ruleTrigger"


class DelayProperty(BaseModel):
    model_config = ConfigDict(extra="ignore")

    hours: str = Field(default="0", description="Hours delay string")
    minutes: str = Field(default="0", description="Minutes delay string")
    seconds: str = Field(default="0", description="Seconds delay string")

    @model_validator(mode="after")
    def validate_delay_values(self) -> DelayProperty:
        try:
            h = int(self.hours)
            m = int(self.minutes)
            s = int(self.seconds)
            if h < 0 or m < 0 or s < 0:
                raise ValueError("Delay components cannot be negative")
            if h == 0 and m == 0 and s == 0:
                raise ValueError("Total delay must be greater than zero")
        except ValueError as err:
            raise ValueError(f"Invalid delay property values: {err}") from err
        return self


class SceneAction(BaseModel):
    model_config = ConfigDict(extra="ignore")

    action_executor: ActionExecutorEnum = Field(..., alias="action_executor", serialization_alias="action_executor")
    executor_property: dict[str, Any] = Field(..., description="Action payload parameters")
    entity_id: str | None = Field(default=None, description="Device ID or Automation ID target")

    @model_validator(mode="after")
    def validate_action_structure(self) -> SceneAction:
        if self.action_executor == ActionExecutorEnum.DELAY:
            # Validate delay property structure
            DelayProperty.model_validate(self.executor_property)
        elif self.action_executor == ActionExecutorEnum.DP_ISSUE:
            if not self.entity_id:
                raise ValueError("entity_id (device_id) is required for dpIssue actions")
            if not self.executor_property:
                raise ValueError("executor_property with DP codes/values is required for dpIssue")
        elif self.action_executor in (
            ActionExecutorEnum.RULE_ENABLE,
            ActionExecutorEnum.RULE_DISABLE,
            ActionExecutorEnum.RULE_TRIGGER,
        ):
            if not self.entity_id and "rule_id" not in self.executor_property:
                raise ValueError("entity_id or executor_property.rule_id is required for rule actions")
        return self


class CreateScenePayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str = Field(..., min_length=1, max_length=64, description="Scene name")
    background: str = Field(
        default="https://images.tuya.com/smart/rule/cover/starry.png",
        description="Background cover image URL",
    )
    actions: list[SceneAction] = Field(..., min_length=1, description="List of scene actions")
    display: dict[str, Any] | None = Field(default=None, description="Display settings")


class UpdateScenePayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = Field(default=None, min_length=1, max_length=64)
    background: str | None = Field(default=None)
    actions: list[SceneAction] | None = Field(default=None, min_length=1)
    display: dict[str, Any] | None = Field(default=None)


class SceneResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    scene_id: str
    name: str
    background: str
    actions: list[SceneAction]
    display: dict[str, Any] | None = None
    enabled: bool = True
