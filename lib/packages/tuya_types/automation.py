from __future__ import annotations

from enum import IntEnum, StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .scene import SceneAction


class EntityTypeEnum(IntEnum):
    DEVICE = 1
    WEATHER = 3
    TIMER = 6
    EXTERNAL = 15


class OperatorEnum(StrEnum):
    EQ = "=="
    GT = ">"
    LT = "<"
    GTE = ">="
    LTE = "<="
    NEQ = "!="


class MatchTypeEnum(IntEnum):
    ANY = 1  # Dispara se qualquer condição for verdadeira (OR)
    ALL = 2  # Dispara se todas as condições forem verdadeiras (AND)
    CUSTOM = 3  # Dispara baseado na fórmula condition_rule (ex: 1&&2||3)


class TimerDisplay(BaseModel):
    model_config = ConfigDict(extra="ignore")

    time: str = Field(..., description="Time of day in HH:MM format", pattern=r"^\d{2}:\d{2}$")
    loops: str = Field(
        ...,
        description="7-bit string indicating active days Sunday-Saturday (e.g. 0111110)",
        pattern=r"^[01]{7}$",
    )
    timezone_id: str = Field(default="America/Sao_Paulo", description="IANA Timezone ID")
    date: str | None = Field(default=None, description="Specific date YYYYMMDD if one-shot")


class ConditionDisplay(BaseModel):
    model_config = ConfigDict(extra="ignore")

    code: str | None = Field(default=None, description="DP code (e.g. switch_1, temp_current)")
    operator: str | None = Field(default=None, description="Comparison operator (==, >, <)")
    value: Any = Field(default=None, description="Target value for evaluation")


class AutomationCondition(BaseModel):
    model_config = ConfigDict(extra="ignore")

    order_num: int = Field(..., ge=1, le=20, description="1-based condition index")
    entity_type: EntityTypeEnum = Field(
        ..., description="Condition entity type (1=device, 6=timer, 3=weather, 15=external)"
    )
    entity_id: str | None = Field(default=None, description="Device ID or Rule ID")
    display: ConditionDisplay | TimerDisplay | dict[str, Any] = Field(..., description="Condition specific details")

    @model_validator(mode="before")
    @classmethod
    def pre_validate_display(cls, data: Any) -> Any:
        if isinstance(data, dict):
            entity_type = data.get("entity_type")
            display = data.get("display")
            if entity_type in (EntityTypeEnum.TIMER, 6, "6") and isinstance(display, dict):
                data["display"] = TimerDisplay.model_validate(display)
            elif entity_type in (EntityTypeEnum.DEVICE, 1, "1") and isinstance(display, dict):
                if not data.get("entity_id"):
                    raise ValueError("entity_id is required for device condition (entity_type=1)")
                data["display"] = ConditionDisplay.model_validate(display)
        return data

    @model_validator(mode="after")
    def validate_condition_payload(self) -> AutomationCondition:
        if self.entity_type == EntityTypeEnum.TIMER:
            if not isinstance(self.display, TimerDisplay):
                self.display = TimerDisplay.model_validate(self.display)
        elif self.entity_type == EntityTypeEnum.DEVICE:
            if not self.entity_id:
                raise ValueError("entity_id is required for device condition (entity_type=1)")
            if not isinstance(self.display, ConditionDisplay):
                self.display = ConditionDisplay.model_validate(self.display)
        return self


class TimeCheckPrecondition(BaseModel):
    model_config = ConfigDict(extra="ignore")

    start: str = Field(..., pattern=r"^\d{2}:\d{2}$", description="Start time HH:MM")
    end: str = Field(..., pattern=r"^\d{2}:\d{2}$", description="End time HH:MM")
    loops: str = Field(..., pattern=r"^[01]{7}$", description="7-bit active days mask")
    timezone_id: str = Field(default="America/Sao_Paulo", description="IANA Timezone")


class AutomationPrecondition(BaseModel):
    model_config = ConfigDict(extra="ignore")

    cond_type: str = Field(default="timeCheck", description="Precondition type")
    display: TimeCheckPrecondition | dict[str, Any] = Field(..., description="Precondition parameters")

    @model_validator(mode="after")
    def validate_precondition(self) -> AutomationPrecondition:
        if self.cond_type == "timeCheck" and isinstance(self.display, dict):
            self.display = TimeCheckPrecondition.model_validate(self.display)
        return self


class CreateAutomationPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str = Field(..., min_length=1, max_length=64, description="Automation name")
    match_type: MatchTypeEnum = Field(default=MatchTypeEnum.ALL, description="Matching rule (1=any, 2=all, 3=custom)")
    condition_rule: str | None = Field(
        default=None, description="Custom rule expression if match_type=3 (e.g. 1&&2||3)"
    )
    conditions: list[AutomationCondition] = Field(..., min_length=1, description="List of trigger conditions")
    preconditions: list[AutomationPrecondition] = Field(default_factory=list, description="List of preconditions")
    actions: list[SceneAction] = Field(..., min_length=1, description="List of actions to execute")


class UpdateAutomationPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = Field(default=None, min_length=1, max_length=64)
    match_type: MatchTypeEnum | None = Field(default=None)
    condition_rule: str | None = Field(default=None)
    conditions: list[AutomationCondition] | None = Field(default=None, min_length=1)
    preconditions: list[AutomationPrecondition] | None = Field(default=None)
    actions: list[SceneAction] | None = Field(default=None, min_length=1)


class AutomationResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    automation_id: str
    name: str
    match_type: MatchTypeEnum
    condition_rule: str | None = None
    conditions: list[AutomationCondition]
    preconditions: list[AutomationPrecondition] = Field(default_factory=list)
    actions: list[SceneAction]
    enabled: bool = True
