import yaml

def open_yaml(file_path):
    with open(file_path, 'r') as f:
        config = yaml.safe_load(f)
    return config



def handle_stream(stream):
    if stream:
        for event in stream:
            # ContentBlockDelta contains the actual text chunks
            if 'contentBlockDelta' in event:
                delta = event['contentBlockDelta'].get('delta')
                if delta and 'text' in delta:
                    yield delta['text']

            # Handle other event types if needed
            elif 'messageStart' in event:
                # Message is starting
                pass
            elif 'contentBlockStart' in event:
                # Content block starting
                pass
            elif 'contentBlockStop' in event:
                # Content block complete
                pass
            elif 'messageStop' in event:
                # Message complete
                break
            elif 'metadata' in event:
                # Contains usage metrics
                metadata = event['metadata']
                print(f"Usage: {metadata.get('usage')}")


def improved_prompt_to_yaml(prompt_string):
    """
    Convert a structured prompt string to a dictionary, handling hierarchy,
    keys, values, and lists more reliably than the original function.
    """

    def get_indentation(line):
        return len(line) - len(line.lstrip(' '))

    # Structure to hold the final result
    result = {}

    # Stack to manage nested structures: (current_container, indent_level)
    # The current_container will be a dict for mapping or a list for sequences.
    # Start with the result dict at an indent level of -1
    stack = [(result, -1)]

    lines = prompt_string.split('\n')
    current_key = None
    multiline_value_lines = []

    # --- Helper to process the previous section ---
    def finalize_previous_section():
        nonlocal current_key, multiline_value_lines
        if current_key is not None and multiline_value_lines:
            content = '\n'.join(multiline_value_lines).strip()
            # Determine where to place the content
            parent_container, _ = stack[-1]
            if isinstance(parent_container, dict):
                # This is a key-value assignment
                parent_container[current_key] = content
            elif isinstance(parent_container, list):
                # This is a list item content assignment
                parent_container.append(content)

            current_key = None
            multiline_value_lines = []

    for line in lines:
        stripped_line = line.lstrip(' ')
        if not stripped_line:
            # Append empty lines to multiline content if already building one
            if multiline_value_lines:
                multiline_value_lines.append('')
            continue

        indent = get_indentation(line)

        # 1. Pop the stack to find the correct parent container for the current indentation level
        while len(stack) > 1 and stack[-1][1] >= indent:
            finalize_previous_section()  # Finalize before changing scope
            stack.pop()

        current_container, current_indent = stack[-1]

        # 2. Check for a new dictionary key or a list item
        if stripped_line.endswith(':') and not stripped_line.startswith('-'):
            # This is a new key-value section (starts with 'Key:')
            finalize_previous_section()

            # The key is the text before the final colon
            new_key = stripped_line[:-1].strip()

            # If the current container is a list, the key is the list item itself
            # This scenario is complex in simple parsing, assuming top-level items are dict keys
            if isinstance(current_container, dict):
                # Check for a specific '?' structure in the problematic YAML
                if new_key.startswith('?'):
                    # Handle the problematic '?' block structure as a single multiline value for the previous key
                    if new_key == '?' and current_key is not None:
                        # This logic is a guess to handle the specific flaw in the provided input
                        # where a key repeats itself with a '?'
                        if multiline_value_lines:
                            multiline_value_lines.append(line)
                        continue

                # Assign a new dictionary for the content of this key
                current_container[new_key] = {}
                current_key = new_key  # Set the current key
                multiline_value_lines = []  # Reset lines

                # Push the new dictionary onto the stack
                stack.append((current_container[new_key], indent))

            elif isinstance(current_container, list):
                # If we encounter 'Key:' inside a list, it's likely a list of objects/dictionaries
                # Create a dict for the new item, and push it onto the stack.
                new_item = {new_key: {}}
                current_container.append(new_item)
                stack.append((new_item[new_key], indent))
                current_key = new_key
                multiline_value_lines = []

        elif stripped_line.startswith('-'):
            # This is a list item (starts with '- ')
            finalize_previous_section()

            # Ensure the current container is a list or convert the current key's value to a list
            if current_key and isinstance(current_container, dict) and current_container[current_key] == {}:
                # The dictionary at this key should be a list
                current_container[current_key] = []
                # Pop the empty dict and push the new list
                stack.pop()
                stack.append((current_container[current_key], current_indent))
                current_container, _ = stack[-1]  # Update current_container reference

            # Get the content after the list marker
            list_item_content = stripped_line[1:].lstrip(' ')

            if ':' in list_item_content:
                # If the list item has a colon, it's a dictionary within the list
                key, value = list_item_content.split(':', 1)
                new_dict = {key.strip(): value.strip() if value.strip() else {}}
                current_container.append(new_dict)
                # Push the new dictionary onto the stack if the value is empty (to check for nested items)
                if not value.strip():
                    stack.append((new_dict[key.strip()], indent + len('- ')))
            else:
                # Simple list item
                current_container.append(list_item_content)

            # Set a placeholder key/line list for subsequent multiline content belonging to this item
            current_key = f"__list_item_{len(current_container) - 1}"
            multiline_value_lines = []

        else:
            # 3. This is part of the content (multiline value)
            if current_key is None and stripped_line:
                # If we are not inside a section (e.g., first line of the document is not a key)
                # This handles content before the first proper key.
                pass
            elif current_key is not None:
                multiline_value_lines.append(line)

    # 4. Finalize the very last section
    finalize_previous_section()

    # 5. Post-processing to clean up the '?' blocks if they were not correctly handled above
    # The '?' blocks caused significant issues in the provided YAML, they seem to be
    # repetitive keys with the content being the value of the non-'?' key.
    # We remove them here for a cleaner output based on the user's intent.
    keys_to_remove = [k for k in result.keys() if k.startswith('? ')]
    for k in keys_to_remove:
        del result[k]

    return result
