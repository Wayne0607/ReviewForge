"""Pi-only evidence packets: Git originals and explicitly identified artifacts.

The legacy packet's single-repository invariant stays unchanged. External bytes
must never masquerade as a file in the reviewed Git tree.
"""

from reviewforge.core.candidate_evidence import CandidateDecision, SourceExcerpt, claim_digest, digest, snapshot
from reviewforge.core.state import Finding as BaseFinding


class Finding(BaseFinding):
    """Reuse claim validation without changing handwritten v5's packet schema."""

    def __post_init__(self):
        evidence = self.evidence
        self.evidence = {}
        super().__post_init__()
        self.evidence = evidence
        if evidence:
            from types import SimpleNamespace

            fixed = evidence.get("snapshot", {})
            validate_packet(evidence, SimpleNamespace(**fixed))


def packet_for(finding, state, sources=None, *, artifacts=None, origin="pi-review-2"):
    packet = {
        "version": 2,
        "snapshot": snapshot(state),
        "claim_sha256": claim_digest(finding),
        "origin": origin,
        "sources": sources or {},
        "artifacts": artifacts or {},
    }
    validate_packet(packet, state)
    return packet


def validate_packet(packet, state):
    if packet.get("version") != 2 or packet.get("origin") != "pi-review-2" or packet.get("snapshot") != snapshot(state):
        raise ValueError("Pi evidence needs its exact fixed snapshot and packet version")
    if set(packet.get("artifacts", {})) - set(packet["sources"]):
        raise ValueError("artifact metadata needs a corresponding original")
    for identity, raw in packet["sources"].items():
        source = SourceExcerpt.model_validate(raw)
        if identity != "source_" + source.sha256[:24]:
            raise ValueError("source id does not match its original")
        artifact = packet.get("artifacts", {}).get(identity)
        if artifact is not None:
            if (
                artifact.get("kind") not in {"dependency", "probe"}
                or artifact.get("snapshot") != snapshot(state)
                or artifact.get("repo") != source.repo
                or artifact.get("sha256") != source.sha
                or artifact.get("path") != source.path
                or not source.repo.startswith("artifact:")
            ):
                raise ValueError("artifact provenance does not match its original and target snapshot")
        elif (
            source.repo != packet["snapshot"]["repo" if source.side == "base" else "head_repo"]
            or source.sha != packet["snapshot"][source.side + "_sha"]
        ):
            raise ValueError("source belongs to another repository/snapshot")
    return packet


def check_approval(finding, state):
    validate_packet(finding.evidence, state)
    if finding.evidence["claim_sha256"] != claim_digest(finding):
        raise ValueError("candidate, original evidence and current snapshot are not the same revision")
    decision = CandidateDecision.model_validate(finding.assessment)
    if (
        finding.evidence["claim_sha256"] != claim_digest(finding)
        or decision.outcome != "confirmed"
        or decision.claim_sha256 != claim_digest(finding)
        or decision.evidence_sha256 != digest(finding.evidence)
    ):
        raise ValueError("publication has no approval for this exact candidate/evidence revision")
