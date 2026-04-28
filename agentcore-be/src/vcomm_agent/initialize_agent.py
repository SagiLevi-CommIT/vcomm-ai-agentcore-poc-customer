from vcomm_agent.orchestration.orchestrator import AdaptiveOrchestrator
from vcomm_agent.utils.prompt_loader import load_prompt


def init_agent():
    """Initialize the agent orchestrator with all required dependencies."""
    client_name = "Chippewa_WI"
    client_id = 65
    local_output_dir = "output"

    sql_prompt_path = "vcomm_agent/prompt/sql_generator_phase_prompt.yaml"
    format_prompt_path = "vcomm_agent/prompt/formatting_prompt_template.yaml"
    classifier_prompt_path = "vcomm_agent/prompt/query_classifier_prompt.yaml"

    resources = dict(
        database_table_details_path="vcomm_agent/prompt/resources/database_table_descriptions.yaml",
        asset_attributes_definitions_path="vcomm_agent/prompt/resources/asset_attributes_definitions.yaml",
        defect_types_definitions_path="vcomm_agent/prompt/resources/defect_definitions.yaml",
        defect_attributes_definitions_path="vcomm_agent/prompt/resources/defect_attributes_definitions.yaml",
        severity_levels_definitions_path="vcomm_agent/prompt/resources/severity_levels_definitions.yaml",
        general_context_path="vcomm_agent/prompt/resources/context_general.yaml"
    )

    orchestrator = AdaptiveOrchestrator(
        config={
            'generator_prompt': sql_prompt_path,
            'formatter_prompt': format_prompt_path,
            'classifier_prompt': classifier_prompt_path,
            'resources': resources,
        },
        logging_dir_root=local_output_dir,
        client_name=client_name,
        client_id=client_id
    )
    return orchestrator
