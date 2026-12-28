"""Агент предлагает ответ или версию поста. Сохраняет её обработчик диалога."""

from .generation import Draft, Message, generate
from .search import links

__all__ = ["Draft", "Message", "generate", "links"]
