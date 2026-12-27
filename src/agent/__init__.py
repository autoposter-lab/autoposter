"""Агент предлагает ответ или версию поста. Сохраняет её обработчик диалога."""

from .generation import Draft, Message, generate

__all__ = ["Draft", "Message", "generate"]
