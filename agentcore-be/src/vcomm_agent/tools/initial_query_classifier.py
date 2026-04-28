import json
from typing import Dict, Any
from vcomm_agent.utils.bedrock_api import BedrockApi
from vcomm_agent.utils.prompt_loader import load_prompt


class InitialClassifier:
    """
    Classifies user queries to determine if database access is needed
    or if the query can be answered directly without database tools.
    """

    def __init__(self, bedrock_client: BedrockApi, classifier_prompt_path: str):
        """
        Args:
            bedrock_client: BedrockApi instance for LLM invocation
            classifier_prompt_path: Path to the classifier prompt YAML file
        """
        self.bedrock_client = bedrock_client
        self.classifier_prompt_path = classifier_prompt_path
        self.latest_prompt = None
        self.latest_classification = None

    def classify_query(self, user_query, **prompt_kwargs) -> Dict[str, Any]:
        """
        Classify if the query needs database access or can be answered directly.

        Args:
            user_query: The user's query string
            **prompt_kwargs: Additional kwargs for prompt template

        Returns:
            Dictionary with classification result:
        """
        classifier_prompt = load_prompt(
            prompt_yaml_path=self.classifier_prompt_path,
            user_query=user_query,
            **prompt_kwargs
        )
        self.latest_prompt = classifier_prompt
        self.latest_classification = {}

        try:
            message = {"text": classifier_prompt}
            response = self.bedrock_client.invoke(message)
            response_text = response['output']['message']['content'][0]['text']

            # Fix ```json ... ``` wrapping
            if response_text.strip().startswith('```'):
                response_text = response_text.strip().strip('```').strip().strip('```json').strip()

            # Ensure valid JSON
            if not response_text.strip().startswith('{'):
                raise ValueError(
                    f"Classifier response is not valid JSON - starts with: {response_text[:30]}"
                )

            result = json.loads(response_text)
            self.latest_classification = result

        except Exception as e:
            raise Exception(f"Error during query classification: {e}")
