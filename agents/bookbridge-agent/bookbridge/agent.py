"""Bounded per-chunk LangGraph harness; SQLite is the durable commit boundary."""
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from .quality import inspect_translation


class TranslationState(TypedDict, total=False):
    job: dict
    chunk: dict
    previous: str
    translation: str
    finish_reason: str
    issues: list[dict]
    attempts: int


def build_graph(model):
    async def translate(state):
        result = await model.translate(state["job"], state["chunk"], state.get("previous", ""))
        return {"translation": result["translation"], "finish_reason": result["finish_reason"], "attempts": 1}

    def validate(state):
        job = state["job"]
        return {"issues": inspect_translation(state["chunk"]["source"], state["translation"], job["target"], job["glossary"], state["finish_reason"])}

    async def repair(state):
        feedback = [issue["message"] for issue in state["issues"]]
        result = await model.translate(state["job"], state["chunk"], state.get("previous", ""), feedback=feedback)
        return {"translation": result["translation"], "finish_reason": result["finish_reason"], "attempts": state["attempts"] + 1}

    graph = StateGraph(TranslationState)
    graph.add_node("translate", translate)
    graph.add_node("validate", validate)
    graph.add_node("repair", repair)
    graph.add_edge(START, "translate")
    graph.add_edge("translate", "validate")
    graph.add_conditional_edges("validate", lambda s: "repair" if s["issues"] and s["attempts"] < 2 else "end", {"repair": "repair", "end": END})
    graph.add_edge("repair", "validate")
    return graph.compile()
