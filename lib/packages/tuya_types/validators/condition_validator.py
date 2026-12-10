import re
from typing import Any

from ..automation import AutomationCondition, EntityTypeEnum, OperatorEnum


class ConditionValidationError(Exception):
    pass


def validate_loops_mask(loops: str) -> None:
    """Validate 7-bit binary string for weekly recurring schedules (Sunday-Saturday)."""
    if not isinstance(loops, str):
        raise ConditionValidationError("loops must be a string")
    if len(loops) != 7:
        raise ConditionValidationError(f"loops must be exactly 7 characters long, got length {len(loops)}")
    if not re.match(r"^[01]{7}$", loops):
        raise ConditionValidationError(f"loops must contain only '0' and '1', got '{loops}'")


def validate_time_format(time_str: str) -> None:
    """Validate HH:MM 24-hour time format."""
    if not re.match(r"^(?:[01]\d|2[0-3]):[0-5]\d$", time_str):
        raise ConditionValidationError(f"Invalid time format '{time_str}'. Expected 24h format 'HH:MM'")


def validate_operator_for_value(operator: str, value: Any) -> None:
    """Ensure mathematical comparison operators are only used with comparable scalar values."""
    if operator in (OperatorEnum.GT, OperatorEnum.LT, OperatorEnum.GTE, OperatorEnum.LTE):
        if isinstance(value, bool):
            raise ConditionValidationError(f"Operator '{operator}' cannot be used on boolean values")
        if not isinstance(value, (int, float)):
            raise ConditionValidationError(f"Operator '{operator}' requires numeric value, got {type(value).__name__}")


def validate_automation_condition(condition: AutomationCondition) -> None:
    """Full semantic validation of a single automation condition."""
    if condition.entity_type == EntityTypeEnum.TIMER:
        display_dict = condition.display.model_dump() if hasattr(condition.display, "model_dump") else condition.display
        if not isinstance(display_dict, dict):
            raise ConditionValidationError("Timer display must be an object")
        loops = display_dict.get("loops")
        time_str = display_dict.get("time")
        if not loops or not time_str:
            raise ConditionValidationError("Timer condition must include 'loops' and 'time'")
        validate_loops_mask(str(loops))
        validate_time_format(str(time_str))

    elif condition.entity_type == EntityTypeEnum.DEVICE:
        if not condition.entity_id:
            raise ConditionValidationError("Device condition requires a valid entity_id (device_id)")
        display_dict = condition.display.model_dump() if hasattr(condition.display, "model_dump") else condition.display
        code = display_dict.get("code")
        operator = display_dict.get("operator")
        value = display_dict.get("value")
        if not code or operator is None or value is None:
            raise ConditionValidationError("Device condition requires 'code', 'operator', and 'value'")
        validate_operator_for_value(str(operator), value)
