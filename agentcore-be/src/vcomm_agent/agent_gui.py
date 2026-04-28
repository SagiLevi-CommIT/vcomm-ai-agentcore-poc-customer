import sys

from pathlib import Path
import streamlit as st
from datetime import datetime


project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from vcomm_agent.initialize_agent import init_agent
from vcomm_agent.core.enums import MessageStatus


def configure_page():
    """Set up Streamlit page configuration and styling."""
    st.set_page_config(
        page_title="DiAgent",
        page_icon="resources/DI_Logo_white_bright.png",
        layout="wide"
    )

    st.markdown("""
        <style>
        /* Headers and emphasis text */
        h1, h2, h3 {
            color: rgb(25, 45, 70);
        }

        /* Links */
        a {
            color: rgb(25, 45, 70);
        }

        a:hover {
            color: rgb(35, 55, 80);
        }

        /* Code blocks - subtle blue tint */
        .stCodeBlock {
            border-left: 3px solid rgb(25, 45, 70);
        }

        /* Status container accents */
        .streamlit-expanderHeader {
            background-color: rgba(25, 45, 70, 0.1);
        }
        </style>
    """, unsafe_allow_html=True)


def render_header(run_name=None):
    """Render the page header with logo and timestamp."""
    timestamp = datetime.now().strftime('%H:%M:%S')
    col1, col2, col3 = st.columns([3, 6, 3])

    with col1:
        try:
            st.image("resources/DI_Logo_white_bright.png", width=150)
        except:
            st.write("🔷")

    with col3:
        st.caption(f"Session name: {run_name}<br>GUI initialized at: {timestamp}", unsafe_allow_html=True)
    title_text = "Where should we begin?"
    st.markdown(f"<h1 style='text-align: center;'>{title_text}</h1>", unsafe_allow_html=True)


# ============================================================================
# RENDERING UTILITIES
# ============================================================================

def render_step_data(container, data):
    """Render step data in appropriate format based on data type."""
    if isinstance(data, str) and data.strip().upper().startswith(
            ('SELECT', 'INSERT', 'UPDATE', 'DELETE', 'CREATE', 'DROP', 'ALTER')):
        container.code(data, language="sql")
    elif isinstance(data, dict):
        if 'count' in data:
            container.write(f"Retrieved {data['count']} results")
        elif 'sql' in data:
            container.code(data['sql'], language="sql")
        else:
            container.json(data)
    elif isinstance(data, (list, tuple)):
        container.json(data)
    elif data:
        container.write(str(data))


def render_message_history():
    """Render all previous messages from session state."""
    if "messages" not in st.session_state:
        st.session_state.messages = []
    for message in st.session_state.messages:
        with st.chat_message(message["role"]):
            if message["role"] == "user":
                st.markdown(message["content"])
            else:
                if "steps" in message:
                    for step in message["steps"]:
                        with st.status(step["message"], state="complete"):
                            if "data" in step:
                                render_step_data(st, step["data"])
                st.markdown(message["content"])


# ============================================================================
# AGENT INTERACTION
# ============================================================================
def handle_agent_update(update, status_containers, streaming_content, streaming_placeholders):
    """Process a single update from the agent orchestrator."""
    agent_step_name = update['step']
    agent_update_message = update.get('message', 'NO MESSAGE')
    agent_status = update['status']

    ts_str = update['timestamp']

    # message label with timestamp in requested format: ([timestamp] - message)
    label_with_ts = f"[{ts_str}] - {agent_update_message}"

    # Handle error status
    if agent_status == MessageStatus.ERROR.value:
        if agent_step_name not in status_containers:
            status_containers[agent_step_name] = st.status(label_with_ts, expanded=True, state="error")
        else:
            status_containers[agent_step_name].update(
                label=label_with_ts,
                state="error",
                expanded=False
            )
        streaming_content['error'] = agent_update_message

        # Return step info to mark this step as complete (include the labeled message)
        return {"message": label_with_ts, "data": agent_update_message}

    # Create status container if needed
    if agent_step_name not in status_containers:
        new_status_container = st.status(label_with_ts, expanded=False)
        status_containers[agent_step_name] = new_status_container

    status_container = status_containers[agent_step_name]

    # Handle streaming status
    if agent_status == MessageStatus.STREAMING.value:
        if agent_step_name not in streaming_content:
            streaming_content[agent_step_name] = ""
            status_container.update(label=label_with_ts, state=MessageStatus.RUNNING.value, expanded=True)
            with status_container:
                streaming_placeholders[agent_step_name] = st.empty()

        chunk = update.get('data', '')
        streaming_content[agent_step_name] += chunk
        streaming_placeholders[agent_step_name].markdown(streaming_content[agent_step_name])
        # streaming in-progress — no step_info returned yet
        return None

    # Handle complete status
    elif agent_status == MessageStatus.COMPLETE.value:
        update_expanded = update.get('expanded', False)
        step_info = {"message": label_with_ts}
        if not update.get('stream_complete') and 'data' in update:
            with status_container:
                render_step_data(st, update['data'])
            step_info['data'] = update['data']
        if update.get('stream_complete'):
            # Compile final response for streaming steps
            final_response = streaming_content.get(agent_step_name, "")
            step_info['data'] = final_response

        status_container.update(
            label=label_with_ts,
            state="complete",
            expanded=update_expanded
        )

        return step_info

    return None


def compile_final_response(streaming_content):
    """Compile the final response from streaming content.

    Returns error if present, otherwise concatenates all content,
    or returns the last non-empty content if multiple steps streamed.
    """
    if 'error' in streaming_content:
        return streaming_content['error']

    # Collect all non-error content
    contents = [content for step_name, content in streaming_content.items()
                if step_name != 'error' and content]

    if not contents:
        return "No response generated"

    # Return the last content (likely the final formatted response)
    return contents[-1]


def process_user_query(prompt):
    """Process user query through the agent and render results."""
    st.session_state.messages.append({"role": "user", "content": prompt})

    with st.chat_message("user"):
        st.markdown(prompt)

    with st.chat_message("assistant"):
        steps = []
        status_containers = {}
        streaming_content = {}
        streaming_placeholders = {}

        # Process agent updates
        for update in st.session_state.agent.invoke(prompt):
            step_info = handle_agent_update(
                update,
                status_containers,
                streaming_content,
                streaming_placeholders
            )
            if step_info:
                steps.append(step_info)

    final_step = steps[-1] if steps else {}
    final_response = final_step.get('data', '')
    if final_response and isinstance(final_response, str):
        st.markdown(final_response)
    # Save assistant message to history
    st.session_state.messages.append({
        "role": "assistant",
        "content": final_response,
        "steps": steps
    })


def main():
    configure_page()
    if "agent" not in st.session_state:
        st.session_state.agent = init_agent()
        print("Agent initialized")
    run_name = getattr(st.session_state.agent, "run_name", None)
    render_header(run_name)
    render_message_history()

    if prompt := st.chat_input("Ask a question about your data..."):
        process_user_query(prompt)


if __name__ == '__main__':
    main()
