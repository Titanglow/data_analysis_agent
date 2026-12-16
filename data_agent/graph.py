# data_agent/graph.py
from langgraph.graph import StateGraph, START, END
from data_agent.state import AgentState
from data_agent.nodes.analyzer_node import analyzer_node
from data_agent.nodes.reporter_node import reporter_node
from data_agent.nodes.verifier_node import verifier_node, route_after_verify


def build_agent_graph():
    """
    START -> analyzer -> reporter -> verifier -> END 파이프라인 그래프를 생성합니다.
    verifier가 리포트 숫자 오류를 찾으면 reporter로 한 번만 되돌아가 다시 쓰게 합니다(최대 1회).
    """
    workflow = StateGraph(AgentState)
    workflow.add_node("analyzer", analyzer_node)
    workflow.add_node("reporter", reporter_node)
    workflow.add_node("verifier", verifier_node)

    workflow.add_edge(START, "analyzer")
    workflow.add_edge("analyzer", "reporter")
    workflow.add_edge("reporter", "verifier")
    workflow.add_conditional_edges("verifier", route_after_verify, {"reporter": "reporter", "end": END})

    return workflow.compile()
