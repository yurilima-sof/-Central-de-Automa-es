import re
from collections.abc import Sequence

from ..automation import (
    AutomationCondition,
    AutomationPrecondition,
    MatchTypeEnum,
)
from .condition_validator import validate_loops_mask, validate_time_format


class RuleValidationError(Exception):
    pass


def validate_condition_rule_syntax(condition_rule: str, valid_order_nums: set[int]) -> None:
    """
    Validate that condition_rule is a valid boolean expression matching order_nums.
    Example valid strings: "1&&2", "(1||2)&&3", "1&&2||!3"
    """
    if not condition_rule or not condition_rule.strip():
        raise RuleValidationError("condition_rule cannot be empty when match_type is CUSTOM (3)")

    cleaned = condition_rule.replace(" ", "")

    # Tokenize numbers (order_nums)
    tokens = re.findall(r"\d+", cleaned)
    if not tokens:
        raise RuleValidationError("condition_rule must contain at least one condition reference (order_num)")

    for t in tokens:
        order_num = int(t)
        if order_num not in valid_order_nums:
            raise RuleValidationError(
                f"condition_rule references order_num '{order_num}' which is not in the declared conditions {sorted(valid_order_nums)}"
            )

    # Validate allowed characters: digits, &, |, !, (, )
    if not re.match(r"^[0-9&|!()]+$", cleaned):
        raise RuleValidationError(
            f"condition_rule contains illegal characters: '{condition_rule}'. Only digits, &&, ||, !, (, ) are permitted"
        )

    # Check parenthesis balance
    balance = 0
    for char in cleaned:
        if char == "(":
            balance += 1
        elif char == ")":
            balance -= 1
        if balance < 0:
            raise RuleValidationError("Unbalanced parentheses in condition_rule")
    if balance != 0:
        raise RuleValidationError("Unbalanced parentheses in condition_rule")


def validate_match_type_and_rules(
    match_type: MatchTypeEnum,
    condition_rule: str | None,
    conditions: Sequence[AutomationCondition],
) -> None:
    """Validate match_type constraints against conditions and custom rules."""
    if not conditions:
        raise RuleValidationError("At least one condition must be provided")

    order_nums = {c.order_num for c in conditions}
    if len(order_nums) != len(conditions):
        raise RuleValidationError("Condition order_nums must be unique across all conditions")

    if match_type == MatchTypeEnum.CUSTOM:
        if not condition_rule:
            raise RuleValidationError("condition_rule is mandatory when match_type is CUSTOM (3)")
        validate_condition_rule_syntax(condition_rule, order_nums)
    elif condition_rule is not None:
        # If match_type is 1 or 2, condition_rule is ignored or should not contradict
        pass


def validate_timecheck_precondition(precondition: AutomationPrecondition) -> None:
    """Validate timeCheck precondition constraints."""
    if precondition.cond_type == "timeCheck":
        display = (
            precondition.display.model_dump() if hasattr(precondition.display, "model_dump") else precondition.display
        )
        if not isinstance(display, dict):
            raise RuleValidationError("Precondition display must be an object")

        start = display.get("start")
        end = display.get("end")
        loops = display.get("loops")

        if not start or not end or not loops:
            raise RuleValidationError("timeCheck precondition requires 'start', 'end', and 'loops'")

        validate_time_format(str(start))
        validate_time_format(str(end))
        validate_loops_mask(str(loops))
