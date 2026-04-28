import time
from typing import Optional, Dict, Any, List
import io

import boto3
from botocore.exceptions import ClientError

from vcomm_common.logger import setup_logger


class BedrockApi:
    """Class to interact with AWS Bedrock service for VLM/LLM model inference."""

    def __init__(self, config):
        """
        Initialize BedrockApi with configuration from a YAML file.
        """
        self.logger = setup_logger(self.__class__.__name__)

        self.model_id = config['MODEL_ID']
        self.additional_model_fields = config['ADDITIONAL_MODEL_FIELDS']
        self.inference_config = config['INFERENCE_CONFIG']
        self.client_config = config['CLIENT_CONFIG']
        self.max_attempts = config['MAX_ATTEMPTS']
        self.delay = config['DELAY']

        try:
            self.bedrock_client = boto3.client(service_name="bedrock-runtime", **self.client_config)
        except Exception as e:
            self.logger.error(f"Error initializing Bedrock client: {e}")
            raise e

        self.logger.info("Bedrock client initialized")

    def __generate_messages_for_vlm(self,
                                    text: Optional[str] = None,
                                    image: Optional[io.BytesIO] = None) -> Optional[Dict[str, Any]]:
        """
        Generate messages list for VLM input with text and optional image.

        Args:
            text: Input text prompt.
            image: Optional in-memory BytesIO buffer containing image data.
        Returns:
            message: Dictionary formatted for Bedrock API with text and/or image, or None if no content provided.
        """
        content = []
        if text is not None:
            content.append({"text": text})
        if image is not None:
            content.append({"image": {"format": 'png',
                                      "source": {"bytes": image.getvalue()}}
                            })

        message = {"role": "user",
                   "content": content}
        if content:
            return message
        return None

    def __attempt_invoke(self,
                         messages: List[Dict[str, Any]]) -> Dict[str, Any]:
        """
        Attempt to invoke the Bedrock model with retries on failure.
        Args:
            messages: List of message dictionaries for Bedrock API
        Returns:
            response: Response from the model as a dictionary, or None if all attempts fail.
        """
        attempt_id = 0
        while attempt_id < self.max_attempts:
            try:
                response = self.bedrock_client.converse(modelId=self.model_id,
                                                        messages=messages,
                                                        inferenceConfig=self.inference_config,
                                                        additionalModelRequestFields=self.additional_model_fields)
                return response
            except ClientError as err:
                error = err.response['Error']
                message = error['Message']
                code = error['Code']
                if code == 'ValidationException':
                    # Don't retry validation errors (input is incorrect, e.g image too large).
                    message = error['Message']
                    self.logger.error(f"Exiting: A validation error occurred: {message}")
                    break

                self.logger.error(f"A client error occurred - code: {code} ; message: {message}")
                attempt_id += 1
                self.logger.error(f"Attempt {attempt_id} failed, retrying in {self.delay} seconds ")
                time.sleep(self.delay)
        self.logger.error(f"Failed to get response")
        return None

    def stream_response(self, messages):
        """
        Stream response from Bedrock using converse_stream API
        Yields text chunks as they arrive
        """
        response = self.bedrock_client.converse_stream(
            modelId=self.model_id,
            messages=messages,
            inferenceConfig=self.inference_config,
            additionalModelRequestFields=self.additional_model_fields
        )

        # Process the stream
        stream = response.get('stream')
        return stream

    def invoke(self,
               model_input: Dict[str, Any], use_stream: bool = False) -> Optional[Dict[str, Any]]:
        """
        Feed model input to the LLM/VLM model with the given model_id and return response.

        Args:
            model_input: Dictionary with keys 'text' and optionally 'image'.
        Returns:
            response: Response from the model as a dictionary.
        """
        input_text = model_input['text']
        image_buffer = model_input.get('image', None)

        messages = []
        message = self.__generate_messages_for_vlm(input_text, image_buffer)
        messages.append(message)
        if use_stream:
            response = self.stream_response(messages)
        else:
            response = self.__attempt_invoke(messages)
        return response

    def invoke_multi_message(self, image_prompt_blocks, final_instruction):
        """
        Invoke Bedrock model with multiple image+text prompts followed by a final instruction.

        Args:
            image_prompt_blocks: list of dicts, each with:
                - 'text': description for individual image
                - 'image': BytesIO image buffer

            final_instruction: string, a general prompt that refers to all previous images
        Returns:
            model response from bedrock_client
        """
        messages = []
        for block in image_prompt_blocks:
            message = self.__generate_messages_for_vlm(**block)
            if message is not None:
                messages.append(message)

        # Final instruction referring to all prior messages
        messages.append({"role": "user",
                         "content": [{"text": final_instruction}]
                         })
        response = self.__attempt_invoke(messages=messages)
        return response


if __name__ == "__main__":
    from vcomm_agent.utils.general_utils import open_yaml

    bedrock_config_path = "vcomm_agent/configs/bedrock_config.yaml"
    bedrock_config = open_yaml(bedrock_config_path)

    bedrock_api = BedrockApi(bedrock_config)

    model_input = {
        "text": "Describe how your face is stupid, and include a joke about it. Also make it funny.",
    }
    response = bedrock_api.invoke(model_input=model_input)

    print(response['output']['message']['content'][0]['text'])
