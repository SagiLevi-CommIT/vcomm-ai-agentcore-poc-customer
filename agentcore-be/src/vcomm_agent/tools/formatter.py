from vcomm_agent.utils.bedrock_api import BedrockApi
from vcomm_agent.utils.general_utils import handle_stream
from vcomm_agent.utils.prompt_loader import load_prompt

class Formatter:
    def __init__(self, bedrock: BedrockApi, prompt_path: str):
        self.bedrock = bedrock
        self.prompt_path = prompt_path
        self.latest_prompt = None

    def format_results(self, results, plans, user_query, use_stream=False, **prompt_kwargs):
        prompt = load_prompt(
            prompt_yaml_path=self.prompt_path,
            all_phase_results=results,
            all_phase_plans=plans,
            user_query=user_query,
            **prompt_kwargs
        )
        self.latest_prompt = prompt
        message = {"text": prompt}
        resp = self.bedrock.invoke(message, use_stream=use_stream)
        if use_stream:
            return handle_stream(resp)
        return resp
