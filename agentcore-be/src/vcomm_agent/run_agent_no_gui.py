import sys

from pathlib import Path

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from vcomm_agent.initialize_agent import init_agent


def run_query(agent, query):
    print(f"\n{'=' * 60}\nUser Query: {query}\n{'=' * 60}")
    formatted_text_chunks = []

    for step_info in agent.invoke(query):
        step = step_info.get("step")
        status = step_info.get("status")
        data = step_info.get("data")
        message = step_info.get("message", "")

        # Special handling for streaming format_results
        if step == "format_results" and status == "streaming":
            chunk_text = data
            print(chunk_text, end='', flush=True)
            formatted_text_chunks.append(chunk_text)
            continue

        print(f"[{step}] {status.upper()}: {message}")


def main():
    agent = init_agent()

    user_queries = [
        "how many images are associated with each one of my bridges?",
        "show me all bridges inspected after 01.2024"
    ]

    for query in user_queries:
        run_query(agent, query)


if __name__ == '__main__':
    main()