from typing import Dict, Any, Tuple, List
import sqlparse

FORBIDDEN_KEYWORDS = {"INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "TRUNCATE", "EXEC", "CALL"}


class SqlValidator:
    """
    Validates SQL plans to ensure they meet safety and structural requirements.
    """

    def __init__(self, max_rows_limit: int = 5000):
        self.max_rows_limit = max_rows_limit

    def _contains_forbidden(self, sql_text: str) -> bool:
        tokens_upper = {t.value.upper() for t in sqlparse.parse(sql_text)[0].tokens if hasattr(t, 'value')}
        return any(k in tokens_upper for k in FORBIDDEN_KEYWORDS)

    def validate_plan(self, plan: Dict[str, Any]) -> Tuple[bool, List[str]]:
        errors = []
        steps = plan.get("steps", [])
        if not steps:
            errors.append("Plan must contain at least one step.")
        for idx, step in enumerate(steps):
            sql = step.get("sql_template", "")
            if not sql:
                errors.append(f"Step {idx} missing sql_template.")
                continue

            # forbid dangerous SQL operations
            if self._contains_forbidden(sql):
                errors.append(f"Step {step.get('id')} contains forbidden SQL operations.")

            # params_needed enforcement
            if len(step.get("params_needed", [])) > 0:
                for needed_param in step["params_needed"]:
                    # Check that the needed param exists in SQL template (as %({param})s)
                    if f"%({needed_param})s" not in sql:
                        errors.append(f"Step {step.get('id')} param '{needed_param}' not found in sql_template.")

            # expected_columns enforcement
            if len(step.get("expected_columns", [])) == 0:
                errors.append(f"Step {step.get('id')} must specify expected_columns.")

            # max_rows enforcement
            if step.get("max_rows", self.max_rows_limit) > self.max_rows_limit:
                errors.append(f"Step {step.get('id')} requested max_rows exceeds system limit.")
        return (len(errors) == 0, errors)
