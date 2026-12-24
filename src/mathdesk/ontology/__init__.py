"""What is known: one ontology per problem (`local`), and lessons shared by all of them (`lessons`)."""

from mathdesk.ontology.lessons import LessonError, LessonStore
from mathdesk.ontology.local import build_local, label_hypothesis, scan
from mathdesk.ontology.views import (
    LOG_REMINDER,
    agent_slice,
    board_note,
    desk_note,
    open_lessons,
    overview,
    search,
    summary,
)

__all__ = [
    "LOG_REMINDER",
    "LessonError",
    "LessonStore",
    "agent_slice",
    "board_note",
    "build_local",
    "desk_note",
    "label_hypothesis",
    "open_lessons",
    "overview",
    "scan",
    "search",
    "summary",
]
