import re

import yaml

def open_yaml(yaml_file):
    """
    Opens and reads a YAML file and returns its content as a dictionary.

    Args:
        yaml_file (str): The path to the YAML file.

    Returns:
        dict: The content of the YAML file as a dictionary.
    """
    with open(yaml_file, "r") as f:
        config = yaml.safe_load(f)
    return config


def load_prompt_as_string(prompt_yaml_path):
    """
    Loads a YAML file as a raw string without parsing.
    Useful for loading resource files that should be passed as-is to prompts.

    Args:
        prompt_yaml_path (str): The path to the YAML file.

    Returns:
        str: The raw content of the YAML file as a string.
    """
    with open(prompt_yaml_path, 'r', encoding='utf-8') as file:
        yaml_text_string = file.read()
    return yaml_text_string


def load_prompt(prompt_yaml_path, **kwargs):
    for k, v in kwargs.items():
        if not (isinstance(v, str) or isinstance(v, int)):
            raise ValueError(f"Value for {k} must be a string")
    prompt = open_yaml(prompt_yaml_path)
    assembled_prompt = []
    assemble_prompt_content(prompt, assembled_prompt, kwargs)
    assembled_prompt_str = ''.join(assembled_prompt)
    return assembled_prompt_str


def load_prompt_dict(prompt_yaml_path, **kwargs):
    loaded_yaml = open_yaml(prompt_yaml_path)
    prompt_dict = {}
    for key, value in loaded_yaml.items():
        assembled_prompt = []
        assemble_prompt_content(value, assembled_prompt, kwargs)
        assembled_prompt_str = ''.join(assembled_prompt)
        prompt_dict[key] = assembled_prompt_str
    return prompt_dict


def assemble_prompt_content(content, assembled_prompt, kwargs, level=1):
    if isinstance(content, int) or isinstance(content, float):
        content = str(content)

    indent = "  " * (level - 1)

    if isinstance(content, list):
        for item in content:
            assembled_prompt.append(f"{indent}- ")
            assemble_prompt_content(item, assembled_prompt, kwargs, level)
    elif isinstance(content, dict):
        for heading_name, subconfig in content.items():
            heading_format = "*" * level
            assembled_prompt.append(f"{indent}{heading_format} {heading_name} {heading_format}\n")
            assemble_prompt_content(subconfig, assembled_prompt, kwargs, level + 1)
    elif isinstance(content, str):
        text = content
        placeholders = re.findall(r'\{(\w+)\}', text)
        missing_vars = [var for var in placeholders if var not in kwargs]

        if missing_vars:
            raise ValueError(f"Missing variables for prompt: {missing_vars}")

        for var in placeholders:
            text = text.replace(f'{{{var}}}', str(kwargs[var]))

        # Handle multi-line strings with proper indentation
        lines = text.split('\n')
        for i, line in enumerate(lines):
            if i == 0:
                assembled_prompt.append(f"{indent}{line}\n")
            else:
                assembled_prompt.append(f"{indent}{line}\n")
    elif content is None:
        assembled_prompt.append(f"{indent}None\n")
    else:
        raise ValueError(f"Unsupported content type: {type(content)}")


def reverse_prompt(prompt_string):
    lines = prompt_string.strip().split('\n')

    yaml_structure = {}
    level_stack = [(yaml_structure, 0)]
    current_text = []
    current_list = []

    for line in lines:
        # Skip empty lines
        if line.strip() == "":
            continue

        # Detect heading level by counting leading asterisks
        stripped = line.strip()
        if stripped.startswith("*") and stripped.endswith("*"):
            # Extract heading content between asterisks
            level = 0
            for char in stripped:
                if char == "*":
                    level += 1
                else:
                    break

            # Get heading name (remove asterisks from both ends)
            heading_name = stripped.strip("*").strip()

            # Flush any accumulated text or list to previous level
            if current_text:
                if len(level_stack) > 1:
                    parent_dict, _ = level_stack[-2]
                    parent_key = list(parent_dict.keys())[-1]
                    parent_dict[parent_key] = '\n'.join(current_text).strip()
                current_text = []

            if current_list:
                if len(level_stack) > 1:
                    parent_dict, _ = level_stack[-2]
                    parent_key = list(parent_dict.keys())[-1]
                    parent_dict[parent_key] = current_list
                current_list = []

            # Pop stack until we find the right parent level
            while len(level_stack) > 1 and level_stack[-1][1] >= level:
                level_stack.pop()

            # Add new heading to current level
            current_level, _ = level_stack[-1]
            current_level[heading_name] = {}
            level_stack.append((current_level[heading_name], level))

        # Handle list items
        elif stripped.startswith("- "):
            # Flush any accumulated text
            if current_text:
                if len(level_stack) > 1:
                    parent_dict, _ = level_stack[-2]
                    parent_key = list(parent_dict.keys())[-1]
                    parent_dict[parent_key] = '\n'.join(current_text).strip()
                current_text = []

            # Get list item content
            item_content = stripped[2:].strip()
            current_list.append(item_content)

        # Handle regular text content
        else:
            # Flush any accumulated list
            if current_list:
                if len(level_stack) > 1:
                    parent_dict, _ = level_stack[-2]
                    parent_key = list(parent_dict.keys())[-1]
                    parent_dict[parent_key] = current_list
                current_list = []

            text = line.strip()
            if text:
                current_text.append(text)

    # Flush any remaining text or list
    if current_text:
        if len(level_stack) > 1:
            parent_dict, _ = level_stack[-2]
            parent_key = list(parent_dict.keys())[-1]
            parent_dict[parent_key] = '\n'.join(current_text).strip()

    if current_list:
        if len(level_stack) > 1:
            parent_dict, _ = level_stack[-2]
            parent_key = list(parent_dict.keys())[-1]
            parent_dict[parent_key] = current_list

    return yaml_structure


if __name__ == '__main__':
    kwargs = {
        "database_table_details": "table details here",
        "attribute_definitions": "attribute definitions here",
        "defect_definitions": "defect definitions here",
        "user_query": "user query here",
        "previous_plans": "{}",
        "previous_results": "{}",

    }

    data = load_prompt("vcomm_agent/prompt/sql_generator_phase_prompt.yaml", **kwargs)
    # save to file

    revesred = reverse_prompt(data)
    print(revesred)
    with open("test_prompt_output.txt", "w") as f:
        f.write(data)

    with open("test_prompt_reversed.yaml", "w") as f:
        yaml.dump(revesred, f, sort_keys=False)