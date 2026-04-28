import json
from typing import Dict, Any
from vcomm_agent.utils.bedrock_api import BedrockApi
from vcomm_agent.utils.prompt_loader import load_prompt


class SqlGenerator:
    """
    Generates SQL plans for multiple phases dynamically.
    Works with AdaptiveOrchestrator to produce next-phase steps
    given previous results.
    """

    def __init__(self, bedrock: BedrockApi, prompt_path: str):
        self.bedrock = bedrock
        self.prompt_path = prompt_path
        self.latest_prompt = ""

    def generate_phase_plan(
            self,
            user_query: str,
            previous_plans: Dict[str, Any],
            previous_results: Dict[str, Any],
            phase_number: int,
            **prompt_kwargs
    ) -> Dict[str, Any]:
        """
        Generate the next phase plan dynamically.

        Args:
            user_query: Original natural language query from user.
            previous_results: Dict of [phase_id: results] from prior phases.
            previous_plans: Dict of [phase_id: plan] from prior phases.
            phase_number: Current phase number (1-indexed).
            prompt_kwargs: Additional keyword args for prompt formatting.
        Returns:
            JSON dict representing the phase:
            {
                "phase_id": "phase1",
                "description": "...",
                "steps": [
                    {
                        "id": "step1",
                        "sql_template": "...",
                        "params_needed": ["param_name"],
                        "expected_columns": ["col1","col2"],
                        "max_rows": 1000
                    }
                ]
            }
        """
        # Convert previous_results to JSON string for prompt
        prompt = load_prompt(
            prompt_yaml_path=self.prompt_path,
            user_query=user_query,
            previous_results=previous_results,
            previous_plans=previous_plans,
            phase_number=phase_number,
            **prompt_kwargs
        )
        self.latest_prompt = prompt

        message = {"text": prompt}
        response = self.bedrock.invoke(message)

        # Extract text content
        response_text = response['output']['message']['content'][0]['text']

        try:
            response_text = response_text.replace("```json", "").replace("```", "").strip()
            response_dict = json.loads(response_text)


        except json.JSONDecodeError:
            raise ValueError(
                f"LLM response is not valid JSON for phase {phase_number}: {response_text}"
            )
        # Basic validation
        if not response_dict["phase_plan"].get("steps"):
            # No steps → orchestrator will terminate loop
            return {}

        # Clean SQL templates (remove markdown fences if any)
        for step in response_dict["phase_plan"].get("steps", []):
            sql = step.get("sql_template", "")
            step["sql_template"] = sql.replace("```sql", "").replace("```", "").strip()

        return response_dict
