from enum import Enum

class MessageStatus(Enum):
    RUNNING = "running"
    STREAMING = "streaming"
    COMPLETE = "complete"
    ERROR = "error"