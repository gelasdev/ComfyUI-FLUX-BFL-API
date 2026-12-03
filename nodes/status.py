from enum import Enum


class Status(Enum):
    TASK_NOT_FOUND = "Task not found"
    PENDING = "Pending"
    REASONING = "Reasoning"
    GENERATING = "Generating"
    REQUEST_MODERATED = "Request Moderated"
    CONTENT_MODERATED = "Content Moderated"
    NO_CARD_GENERATED = "No Card Generated"
    READY = "Ready"
    ERROR = "Error"
