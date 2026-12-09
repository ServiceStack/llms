"""Task-local workspace policy, inherited by asyncio tasks and asyncio.to_thread."""
from contextvars import ContextVar

workspace_scope = ContextVar("workspace_scope", default=None)

# The user a chat completion runs for, e.g. {"user": "alice"}; None outside of g_chat_completion
chat_user_scope = ContextVar("chat_user_scope", default=None)
