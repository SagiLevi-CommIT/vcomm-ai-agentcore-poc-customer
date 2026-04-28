from vcomm_agent.utils.general_utils import open_yaml


class StaticDataRetriever:
    def __init__(self):
        pass

    @staticmethod
    def get_database_table_details(table_descriptions_path: str) -> str:
        """Get the data description for usable tables in the database."""
        table_descriptions = open_yaml(table_descriptions_path)
        schema_str = ""

        for table_name, table_info in table_descriptions.items():
            schema_str += f"Table: {table_name}\n"
            schema_str += f"  Description: {table_info.get('description', '')}\n"
            schema_str += f"  Columns:\n"

            for column in table_info.get('columns', []):
                col_name = column.get('name', '')
                col_type = column.get('type', '')
                col_desc = column.get('description', '')
                schema_str += f"    - {col_name} ({col_type}): {col_desc}\n"

            schema_str += "\n"

        return schema_str

    @staticmethod
    def get_definitions_from_yaml(attributes_path: str, main_key: str) -> str:
        """Get the data description for attributes from a YAML file."""
        attributes_data = open_yaml(attributes_path)
        header = main_key.replace('_', ' ').capitalize()
        attributes_str = f"{header}:\n"

        for attribute in attributes_data.get(main_key, []):
            attributes_str += "\n-"
            for key, value in attribute.items():
                attributes_str += f"{key}: {value}\n"

        return attributes_str


if __name__ == '__main__':
    table_details_path = "vcomm_agent/prompt/resources/database_table_descriptions.yaml"
    attribute_definitions_path = "vcomm_agent/prompt/resources/attribute_definitions.yaml"
    defect_definitions_path = "vcomm_agent/prompt/resources/defect_definitions.yaml"

    retriever = StaticDataRetriever()

    table_details = retriever.get_database_table_details(table_details_path)
    print("Database Table Details:\n", table_details)

    attribute_definitions = retriever.get_definitions_from_yaml(attribute_definitions_path, 'attributes')
    print("Attribute Definitions:\n", attribute_definitions)

    defect_definitions = retriever.get_definitions_from_yaml(defect_definitions_path, 'defect_types')
    print("Defect Definitions:\n", defect_definitions)