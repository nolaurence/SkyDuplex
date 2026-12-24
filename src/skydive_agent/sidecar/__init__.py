"""Sidecar WebSocket engine, System 1 fast-path router, and high-risk safety approval gate."""
from .engine import SidecarSession
from .fast_path import match_fast_path_commands
from .safety import ApprovalGate, RiskAssessment, assess_action_risk, assess_intent_risk

__all__ = [
    "ApprovalGate",
    "RiskAssessment",
    "SidecarSession",
    "assess_action_risk",
    "assess_intent_risk",
    "match_fast_path_commands",
]
