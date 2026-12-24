"""What is known: one ontology per problem (`local`), and lessons shared by all of them (`lessons`)."""

from mathdesk.ontology.lessons import LessonError, LessonStore
from mathdesk.ontology.local import build_local, label_hypothesis, scan
from mathdesk.ontology.views import agent_slice, open_lessons, overview, search, summary

__all__ = [
    "LessonError",
    "LessonStore",
    "agent_slice",
    "build_local",
    "label_hypothesis",
    "open_lessons",
    "overview",
    "scan",
    "search",
    "summary",
]
