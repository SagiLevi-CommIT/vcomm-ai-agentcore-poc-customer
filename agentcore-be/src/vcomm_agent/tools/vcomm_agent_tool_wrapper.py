import time
import traceback
from strands import tool
from vcomm_agent.initialize_agent import init_agent
from vcomm_common.logger import setup_logger

logger = setup_logger("DIQueryExecutor")

@tool
def execute_vcomm_query(query: str) -> str:
    """Execute a DI query using the pre-initialized orchestrator agent."""
    total_start = time.time()
    
    try:
        logger.info(f"Starting query: {query[:100]}...")
        agent = init_agent()
        logger.info("Agent initialized")
        formatted_chunks = []
        result = None
        
        for step_info in agent.invoke(query):
            step = step_info.get("step")
            status = step_info.get("status")
            data = step_info.get("data")
            message = step_info.get("message", "")
            runtime_ms = step_info.get("runtime_ms")
            
            if step == "format_results" and status == "streaming":
                formatted_chunks.append(data)
                continue
            
            runtime_str = f" ({runtime_ms}ms)" if runtime_ms is not None else ""
            logger.info(f"[{step}] {status.upper()}: {message}{runtime_str}")
            
            if step == "simple_response" and status == "complete" and data:
                result = data
            elif step == "format_results" and status == "complete":
                result = "".join(formatted_chunks) if formatted_chunks else ""
        
        total_runtime = round((time.time() - total_start) * 1000, 2)
        
        if formatted_chunks:
            final_result = "".join(formatted_chunks)
        elif result:
            final_result = result
        else:
            final_result = "No response generated"
        
        logger.info(f"Query completed in {total_runtime}ms, response length: {len(final_result)} chars")
        return final_result
        
    except Exception as e:
        total_runtime = round((time.time() - total_start) * 1000, 2)
        logger.error(f"ERROR after {total_runtime}ms: {str(e)}\n{traceback.format_exc()}")
        return f"Error executing query: {str(e)}"
