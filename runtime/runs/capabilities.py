"""The `capabilities` command: provider capabilities plus the runtime features hosts may rely on."""
from __future__ import annotations

import argparse
from typing import Any


def describe(runtime, args: argparse.Namespace) -> dict[str, Any]:
    """Return the capability document for the selected provider and, with --agent, its session."""
    session = None
    if args.agent:
        session = runtime.load_session(runtime.resolve_project_root(args.project_root), args.agent)
    provider = runtime.adapters.provider_for(args.model, args.provider, {**session, "sessionId": None} if session else None)
    executable = (args.codex or (session or {}).get("codex") or "codex") if provider == "codex" else runtime.adapters.adapter(provider).executable(args, session)
    capabilities = dict(runtime.adapters.adapter(provider).inspect_capabilities(executable))
    # Provider-independent runtime features. Hosts pass --work-profile and give per-class failure
    # guidance only when reported; `pendingLessons` marks runs that complete with unsaved captures.
    # `responseContract` is the newest Work response contract this runtime creates runs under
    # (2: receipt fields in the structured final output); `revisionLimitPause` marks loops whose
    # public state carries the structured `pause` a Human decides on.
    # `workIsolation`: Main runs accept --work-isolation on|off and loops inherit it.
    # `restrictedWorkProfiles`: --work-profile also accepts explore and scribe; the name is historical, they limit no permissions.
    # `designerWorkProfile`: --work-profile also accepts designer, which makes images and runs only on OpenAI or Google models.
    # Work-area domains were removed (Human decision 2026-11-05): `taskDomain`, `projectDomains` and
    # `domainMembership` are no longer advertised, so hosts send no domain guidance.
    # `modelRecommendation`: allocation `taskType` plus loop start --model-catalog-file records a detected-model recommendation.
    # `providerHandoff`: loop.py handoff moves the current Work task to a new linked session on another provider/model.
    # `conductorGuidance`: the orchestrate route instruction is the complete conductor-mode guidance; hosts add only
    # Human-selected settings (models, permissions, Work isolation) and no conductor rules of their own.
    for operation in ("submit", "send"):
        capabilities[operation] = {**capabilities[operation], "workProfile": True, "restrictedWorkProfiles": True, "designerWorkProfile": True, "roleDirectExceptions": True,
                                   "taskAllocation": True, "failureClass": True,
                                   "modelRecommendation": True, "providerHandoff": True, "conductorGuidance": True,
                                   # `providerMigration`: exec.py migrate moves an idle Main conversation to another provider.
                                   "providerMigration": True,
                                   "pendingLessons": True, "documentContext": True,
                                   # `roleModelCandidates`: --agent-models captures role settings with the
                                   # Main run; loop.py start resolves a role's candidates with a stated reason.
                                   "roleModelCandidates": True, "intentUnderstanding": True,
                                   "responseContract": runtime.receipt_contracts.RESPONSE_CONTRACTS[-1],
                                   "revisionLimitPause": True, "taskWorkspaces": True,
                                   "workIsolation": True}
    # `compact`: exec.py compact-conversation compacts an idle session of this provider in place.
    from adapters import adapter
    from execution.conversation import compaction
    capabilities["compact"] = {"supported": compaction.supported(provider, adapter)}
    if session is not None and session.get("sessionId"):
        # A started conversation keeps its provider; hosts can mark models on other providers.
        capabilities["send"] = {**capabilities["send"], "sessionProvider": session.get("provider", "codex")}
    if session is not None and "executionPolicy" in session:
        capabilities["executionMode"] = (
            "bypass"
            if session.get("humanApprovalPolicy") == "bypass"
            else runtime.execution_policy.session_policy(session)["sandboxPolicy"]["type"]
        )
    return capabilities
