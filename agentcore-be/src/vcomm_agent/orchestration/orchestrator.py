import json
import os
import uuid
from typing import Dict, Any
from datetime import datetime
import re

import yaml

from vcomm_agent.tools.sql_generator import SqlGenerator
from vcomm_agent.tools.sql_validator import SqlValidator
from vcomm_agent.tools.sql_executor import SqlExecutor
from vcomm_agent.tools.formatter import Formatter
from vcomm_agent.tools.initial_query_classifier import InitialClassifier
from vcomm_agent.utils.bedrock_api import BedrockApi
from vcomm_agent.core.enums import MessageStatus
from vcomm_agent.utils.general_utils import open_yaml
from vcomm_agent.utils.prompt_loader import reverse_prompt, load_prompt_as_string

from vcomm_common.database import DatabaseAPI
from vcomm_common.aws import S3Api
from vcomm_common.logger import setup_logger


class AdaptiveOrchestrator:
    BEDROCK_CONFIG_PATH = "vcomm_agent/configs/bedrock_config.yaml"
    PLANNER_PHASE_NUMBER_LIMIT = 6  # Max number of phases - terminate when reached
    """
    Self-contained agent orchestrating multiphase SQL execution:
    - Classifies queries to determine if database access is needed
    - Answers simple queries directly without database tools
    - Generates SQL phases dynamically for data queries
    - Executes steps sequentially
    - Formats final output
    - Logs all prompts and results
    - Tracks timing for each step and total execution time
    """

    def __init__(self, config: Dict[str, Any], logging_dir_root: str, client_name: str, client_id: int):
        self.logger = setup_logger(self.__class__.__name__)
        self.config = config
        self.logging_dir_root = logging_dir_root
        self.client_name = client_name
        self.client_id = client_id
        self.logging_dir = None
        self.run_name = None
        self.prepare_run(logging_dir_root)

        bedrock_config = open_yaml(self.BEDROCK_CONFIG_PATH)
        self.bedrock_client = BedrockApi(bedrock_config)
        self.db_api = DatabaseAPI('stg', use_aws=True)
        self.s3_api = S3Api(bucket_name='di.research')

        # Internal tools
        self.query_classifier = InitialClassifier(self.bedrock_client, config['classifier_prompt'])
        self.sql_generator = SqlGenerator(self.bedrock_client, config['generator_prompt'])
        self.sql_validator = SqlValidator(max_rows_limit=config.get('max_rows_limit', 1000))
        self.sql_executor = SqlExecutor(self.db_api)
        self.formatter = Formatter(self.bedrock_client, config['formatter_prompt'])

        # State variables for multiphase execution
        self.query_results_dir = None
        self.query_timestamp = None
        self.query_run_name = f"query_default"
        self.current_agent_step = 'Default Step'
        self.previous_results = {}
        self.previous_plans = {}
        self.phase_number = 1

    def prepare_run(self, logging_dir_root):
        timestamp = datetime.now().strftime("%Y_%m_%d__%H_%M_%S")
        session_id = str(uuid.uuid4())[:8]  # Short unique ID
        run_name = f"{timestamp}__{session_id}"
        run_day = timestamp.split("__")[0]
        logging_dir = os.path.join(logging_dir_root, run_day, run_name)
        os.makedirs(logging_dir, exist_ok=True)

        self.run_name = run_name
        self.logging_dir = logging_dir

    def _reset_query_state(self, user_query: str):
        """Reset state variables for a new query."""
        self.query_results_dir = None
        self.query_timestamp = None
        self.query_run_name = f"query_default"
        self.current_agent_step = 'Default Step'
        self.previous_results = {}
        self.previous_plans = {}
        self.phase_number = 1

        # Prepare file path
        self.query_timestamp = datetime.now().strftime("%Y_%m_%d__%H_%M_%S")
        clean_query = re.sub(r'[^\w\-.]', '_', user_query[:20]).strip('._')
        self.query_run_name = f"{self.query_timestamp}_{clean_query}"
        self.query_results_dir = os.path.join(self.logging_dir, self.query_run_name)

    def _handle_simple_query(self, user_query: str, classification: Dict[str, Any]):
        """
        Handle queries that don't require database access.
        Yields streaming response.
        """
        self.current_agent_step = 'simple_response'

        yield self._yield_response(
            step=self.current_agent_step,
            status=MessageStatus.RUNNING,
            message='Processing query...'
        )

        self._log_to_tool_dir("classifier", "01_classification.json", {
            "user_query": user_query,
            "classification": classification,
        })

        direct_response = classification.get("direct_response", "")

        self._log_to_tool_dir("classifier", "02_response.json", {
            "response": direct_response,
        })

        yield self._yield_response(
            step=self.current_agent_step,
            status=MessageStatus.COMPLETE,
            message='Response complete.',
            data=direct_response
        )

    def _multi_phase_planning(self, user_query: str, **prompt_kwargs):
        # Generate Multi Phased Plan and Execute Phases
        while True:
            # Generate next phase plan
            phase_number = self.phase_number

            if phase_number >= self.PLANNER_PHASE_NUMBER_LIMIT:
                yield self._yield_response(
                    step='multi_phase_planning',
                    status=MessageStatus.COMPLETE,
                    message='Maximum number of phases reached. Terminating.'
                )
                break

            self.current_agent_step = f'phase_{phase_number}_plan_generation'

            generator_input = {
                "user_query": user_query,
                "previous_results": self._generate_pretty_string_from_dict(self.previous_results),
                "previous_plans": self._generate_pretty_string_from_dict(self.previous_plans),
                "phase_number": phase_number,
            }
            self._log_to_tool_dir("generator", f"phase_{phase_number}_01_input.json", generator_input)
            msg_prefix = f'[Data retrieval] [Phase {phase_number}] '
            yield self._yield_response(
                step=self.current_agent_step,
                status=MessageStatus.RUNNING,
                message=f'{msg_prefix}[Planning]: Generating plan...'
            )

            plan_response = self.sql_generator.generate_phase_plan(
                **generator_input,
                **prompt_kwargs
            )
            self._log_to_tool_dir("generator", f"phase_{phase_number}_01_prompt.yaml", self.sql_generator.latest_prompt)
            self._log_to_tool_dir("generator", f"phase_{phase_number}_01_prompt.txt", self.sql_generator.latest_prompt)

            phase_plan = plan_response.get('phase_plan', {})
            phase_plan_reasoning = plan_response.get('reasoning', {})

            self._log_to_tool_dir("generator", f"phase_{phase_number}_02_output.json", {
                "phase_plan": phase_plan,
                "reasoning": phase_plan_reasoning,
            })

            if not phase_plan or not phase_plan.get("steps"):
                yield self._yield_response(
                    step=self.current_agent_step,
                    status=MessageStatus.COMPLETE,
                    message=f'{msg_prefix}[Planning]: Terminating',
                    data=plan_response
                )
                break  # No further steps

            yield self._yield_response(
                step=self.current_agent_step,
                status=MessageStatus.COMPLETE,
                message=f'{msg_prefix}[Planning]: Plan generated.',
                data=plan_response
            )

            # Validate plan
            self.current_agent_step = f'phase_{phase_number}_validation'

            yield self._yield_response(
                step=self.current_agent_step,
                status=MessageStatus.RUNNING,
                message=f'{msg_prefix}[Validation]: Validating...'
            )

            self._log_to_tool_dir("validator", f"phase_{phase_number}_01_input.json", {
                "phase_plan": phase_plan,
            })

            ok, errors = self.sql_validator.validate_plan(phase_plan)

            self._log_to_tool_dir("validator", f"phase_{phase_number}_02_output.json", {
                "validation_passed": ok,
                "errors": errors if not ok else None,
            })

            if not ok:
                yield self._yield_response(
                    step=self.current_agent_step,
                    status=MessageStatus.ERROR,
                    message='Validation failed: ' + '; '.join(errors)
                )
                break

            yield self._yield_response(
                step=self.current_agent_step,
                status=MessageStatus.COMPLETE,
                message=f'{msg_prefix}[Validation]: Validated.'
            )

            # Execute steps
            phase_results = {}
            for step in phase_plan['steps']:
                self.current_agent_step = f'phase_{phase_number}_step_{step["id"]}'

                yield self._yield_response(
                    step=self.current_agent_step,
                    status=MessageStatus.RUNNING,
                    message=f'{msg_prefix}[Step {step["id"]}]: Executing...'
                )
                query_params = step['query_params']

                self._log_to_tool_dir("executor", f"phase_{phase_number}_step_{step['id']}_01_input.json", {
                    "step_id": step['id'],
                    "sql_template": step['sql_template'],
                    "params": query_params,
                    "max_rows": step['max_rows'],
                })

                retrieved_sql_results = self.sql_executor.execute(
                    sql_template=step['sql_template'],
                    params=query_params,
                    max_rows=step['max_rows']
                )

                self._log_to_tool_dir("executor", f"phase_{phase_number}_step_{step['id']}_02_output.json", {
                    "step_id": step['id'],
                    **retrieved_sql_results,
                })
                data_table = retrieved_sql_results.get('table_string')
                if data_table is not None:
                    self._log_to_tool_dir("executor", f"phase_{phase_number}_step_{step['id']}_02_output.txt", data_table)

                # Check data stats in formatter!!
                phase_results_current_step = {k: v for k, v in retrieved_sql_results.items() if
                                              k in ['table_string', 'column_stats', 'total_sample_count']}
                phase_results[step['id']] = phase_results_current_step

                yield self._yield_response(
                    step=self.current_agent_step,
                    status=MessageStatus.COMPLETE,
                    message=f'{msg_prefix}[Step {step["id"]}]: Executed.',
                    data=retrieved_sql_results
                )

            self.previous_results[phase_number] = phase_results
            self.previous_plans[phase_number] = phase_plan
            self.phase_number += 1

    def _generate_pretty_string_from_dict(self, data: Dict[str, Any]) -> str:
        if not data:
            return "No data available."
        pretty_str = yaml.dump(
            data,
            default_flow_style=False,
            sort_keys=False,
            allow_unicode=True,
            indent=2
        )
        return pretty_str

    def _format_final_results(self, user_query: str, **prompt_kwargs):
        self.current_agent_step = 'format_results'

        yield self._yield_response(
            step=self.current_agent_step,
            status=MessageStatus.RUNNING,
            message='Formatting results...'
        )

        formatter_input = dict(
            results=self._generate_pretty_string_from_dict(self.previous_results),
            plans=self._generate_pretty_string_from_dict(self.previous_plans),
            user_query=user_query,
            use_stream=True,
            client_name=self.client_name,
            client_id=self.client_id,
            **prompt_kwargs)

        self._log_to_tool_dir("formatter", "01_input.json", {
            **formatter_input
        })
        formatted_output = self.formatter.format_results(**formatter_input)

        # Log prompt input
        self._log_to_tool_dir("formatter", "01_prompt.yaml", self.formatter.latest_prompt)
        self._log_to_tool_dir("formatter", "01_prompt.txt", self.formatter.latest_prompt)

        formatted_chunks = ""
        for chunk in formatted_output:
            formatted_chunks += chunk
            yield self._yield_response(
                step=self.current_agent_step,
                status=MessageStatus.STREAMING,
                message='',
                data=chunk
            )

        self._log_to_tool_dir("formatter", "02_output.txt", formatted_chunks)

        yield self._yield_response(
            step=self.current_agent_step,
            status=MessageStatus.COMPLETE,
            message='Formatting complete.',
            stream_complete=True,
            expanded=True
        )

    def _classify_initial_query(self, user_query: str, **query_kwargs):
        self.current_agent_step = 'classify_query'

        yield self._yield_response(
            step=self.current_agent_step,
            status=MessageStatus.RUNNING,
            message='Analyzing query...'
        )

        self.query_classifier.classify_query(
            user_query,
            **query_kwargs
        )
        classification = self.query_classifier.latest_classification

        # Log classifier prompt and classification result
        self._log_to_tool_dir("classifier", "00_prompt.yaml", self.query_classifier.latest_prompt)
        self._log_to_tool_dir("classifier", "00_prompt.txt", self.query_classifier.latest_prompt)

        db_required = classification["classification"] == "DB_REQUIRED"
        message = f'Query classified: {"Database access needed" if db_required else "Direct response"}'

        yield self._yield_response(
            step=self.current_agent_step,
            status=MessageStatus.COMPLETE,
            message=message,
            data=classification
        )
        return classification

    def _log_to_tool_dir(self, tool_name: str, file_name: str, data: Any):
        """Log data to a specific tool's directory."""
        if isinstance(data, dict) and 'timestamp' not in data:
            data['timestamp'] = datetime.now().strftime("%Y_%m_%d__%H_%M_%S")
        query_results_dir = self.query_results_dir
        if tool_name is None or tool_name == "":
            tool_dir = query_results_dir
        else:
            tool_dir = os.path.join(query_results_dir, tool_name)
        file_path = os.path.join(tool_dir, file_name)
        os.makedirs(os.path.dirname(file_path), exist_ok=True)

        # Save based on file extension
        # JSON
        if file_name.lower().endswith('.json'):
            try:
                os.makedirs(os.path.dirname(file_path), exist_ok=True)
                with open(file_path, 'w') as f:
                    json.dump(data, f, indent=4)
            # If cannot save as JSON, save as TXT
            except Exception as e:
                self.logger.warning(f"Failed to save as JSON, saving as TXT: {file_name}. Error: {e}")
                with open(file_path.replace('.json', '.txt'), 'w') as f:
                    f.write(str(data))
        # TXT
        elif file_name.lower().endswith('.txt'):
            with open(file_path, 'w') as f:
                f.write(str(data))
        # CSV
        elif file_name.lower().endswith('.csv'):
            if hasattr(data, 'to_csv'):
                data.to_csv(file_path, index=False)
            else:
                raise ValueError("Data provided is not a DataFrame for CSV logging.")
        # YAML
        elif file_name.lower().endswith('.yaml') or file_name.lower().endswith('.yml'):
            # Try to convert data to dict if possible
            try:
                if isinstance(data, str):
                    data = reverse_prompt(data)
            except Exception:
                pass
            with open(file_path, 'w') as f:
                yaml.dump(data, f, default_flow_style=False, sort_keys=False, allow_unicode=True)
        else:
            raise NotImplementedError(f"Unsupported file format for logging: {file_name}")

        # Upload to S3 (optional)
        try:
            tool_dir_relpath = os.path.relpath(tool_dir, self.logging_dir_root)
            self.s3_api.upload_file_to_s3(source_local_path=file_path,
                                          target_s3_key=f"vcomm_agent/logs/{tool_dir_relpath}/{file_name}",
                                          )
        except Exception as e:
            self.logger.warning(f"Failed to upload log to S3: {file_name}. Error: {e}")

    def _yield_response(self, step: str, status: MessageStatus, message: str, timestamp: str = None, **kwargs) -> Dict[
        str, Any]:
        """
        Helper method to ensure all yielded responses have the required fields:
        step, status, message, and timestamp. If timestamp is not provided, it defaults to isoformat.
        """
        if timestamp is None:
            timestamp = datetime.now().strftime("%Y_%m_%d__%H_%M_%S")

        response = {
            'step': step,
            'status': status.value,
            'message': message,
            'timestamp': timestamp
        }
        response.update(kwargs)
        return response

    def load_prompt_kwargs(self):
        resources = self.config['resources']
        prompt_kwargs = {}
        for res_key, res_path in resources.items():
            kwarg_key = res_key.replace('_path', '')
            prompt_kwargs[kwarg_key] = load_prompt_as_string(res_path)
        return prompt_kwargs

    def invoke(self, user_query: str):
        """
        Execute on the user query, yielding streaming responses.

        Architecture:
        1. Reset state for new query
        2. Load static data (DB schema, attribute definitions, defect definitions)
        3. Classify query (DB access needed or not)
        4.1. If no DB access needed, handle directly
        4.2. If DB access needed, enter multiphase planning of SQL queries and execution loop
        5. Format final results
        """
        try:
            self._reset_query_state(user_query)

            self._log_to_tool_dir('', "00_user_query.json", {"user_query": user_query, })

            prompt_kwargs = self.load_prompt_kwargs()

            prompt_kwargs = dict(
                user_query=user_query,
                client_name=self.client_name,
                client_id=self.client_id,
                **prompt_kwargs
            )

            # Classify the query - does it need DB access?
            yield from self._classify_initial_query(**prompt_kwargs)
            query_classification = self.query_classifier.latest_classification["classification"]
            db_required = query_classification == "DB_REQUIRED"
            if not db_required:
                # If no database access needed, handle directly
                yield from self._handle_simple_query(user_query, self.query_classifier.latest_classification)
                return
            else:
                # Otherwise, proceed with database query execution
                yield from self._multi_phase_planning(**prompt_kwargs)
                yield from self._format_final_results(user_query,
                                                      general_context=prompt_kwargs['general_context'])
        except Exception as e:
            yield self._yield_response(
                step=self.current_agent_step,
                status=MessageStatus.ERROR,
                message=f"Error in step {self.current_agent_step}:\n {str(e)}"
            )
