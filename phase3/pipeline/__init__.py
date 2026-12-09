"""Phase 3B pipeline primitives (SignalLoader, InputBuilder, bundle DTOs).

This package hosts the glue between the Phase 3B ingestion adapters and the
scoring layers. Run 1 (Task 3) intentionally ships only the data loading and
input-shaping helpers – no scoring orchestration, snapshotting, or graph writes.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from phase3.datamodel import DimensionResult
from phase3.datamodel.signals import Signal

ScorerType = Literal["macro", "industry", "company"]


@dataclass(frozen=True)
class LoadedSignals:
    """Container produced by SignalLoader.

    Attributes:
        signals: List of hydrated Signal datamodels.
        source: Human readable hint (e.g. DB path) for debugging.
        filters: Dict of query filters that produced the signals.
    """

    signals: list[Signal] = field(default_factory=list)
    source: str = ""
    filters: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class InputDimension:
    """Per-dimension inputs passed to scorers.

    Each dimension carries:
        values: Arbitrary scoring inputs (numeric or categorical values).
        signal_ids: Raw signals that contributed to this dimension.
        confidence: Optional confidence override (0-1).
        warnings: Human readable warnings about missing data.
    """

    values: dict[str, object] = field(default_factory=dict)
    signal_ids: list[str] = field(default_factory=list)
    confidence: float | None = None
    warnings: list[str] = field(default_factory=list)
    # Freshness metadata captured per contributing signal, keyed by
    # signal_id. Only the governance keys are copied (freshness_status,
    # freshness_age, data_class, source_date, requested_date, day_type)
    # so the bundle does not drag whole signal payloads around.
    provenance: dict[str, dict[str, object]] = field(default_factory=dict)
    # Signal supplying each final value. signal_ids also retains superseded IDs.
    value_signal_ids: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class InputBundle:
    """Typed scorer input bundle emitted by InputBuilder.

    Attributes:
        scorer_type: "macro" | "industry" | "company".
        entity_type / entity_id: Target entity for the scorer.
        date_bucket: YYYY-MM-DD bucket shared by the signals.
        dimensions: Map of dimension name -> InputDimension.
        warnings: Global warnings (missing data, gaps).
        evidence_dimension_results: Optional cache of per-dimension aggregated
            data (Phase 3B later runs will store DimensionResult output).
    """

    scorer_type: ScorerType
    entity_type: str
    entity_id: str
    date_bucket: str
    dimensions: dict[str, InputDimension] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    evidence_dimension_results: dict[str, DimensionResult] = field(default_factory=dict)
    generated_at: datetime = field(default_factory=datetime.utcnow)
    # Score-level freshness roll-up over every provenance-tagged
    # signal in ``dimensions`` (see phase3.freshness_rollup). Empty
    # when no signal carried freshness metadata.
    freshness: dict[str, object] = field(default_factory=dict)


__all__ = [
    "LoadedSignals",
    "InputDimension",
    "InputBundle",
]

# SnapshotWriter lives in a sibling module to avoid a circular import
# with `scoring_pipeline` (which defines the SnapshotSink Protocol that
# SnapshotWriter satisfies). Re-exported here so callers can reach it
# via the same `phase3.pipeline` namespace.
from phase3.pipeline.snapshot_writer import SnapshotWriter, SnapshotWriterConfig  # noqa: E402

# GraphWriter (Phase 3B Task 4) lives in a sibling module to avoid a
# circular import with `scoring_pipeline` (it consumes PipelineResult).
# Re-exported here so callers can reach it via the same `phase3.pipeline`
# namespace.
from phase3.pipeline.graph_writer import (  # noqa: E402
    GraphWriteResult,
    GraphWriter,
    GraphWriterStore,
    make_entity_node_id,
    make_score_node_id,
    make_signal_node_id,
    make_source_node_id,
)

# Evidence Integration (Phase 3B Task 4 Run 3) — attach evidence-trace
# metadata to a PipelineResult. Lives in a sibling module to keep the
# pipeline pure (it does not import the graph tracer here).
from phase3.pipeline.evidence_integration import (  # noqa: E402
    attach_evidence_metadata,
    evidence_summary,
    metadata_has_evidence,
    trace_warnings_only,
)

# End-to-End Intelligence Pipeline (Phase 3B Task 5 Run 1) — composes
# ScoringPipeline + GraphWriter + EvidenceChainAdapter. Lives in a
# sibling module to keep the wiring isolated from the leaf components.
from phase3.pipeline.intelligence_pipeline import (  # noqa: E402
    EvidenceQueryHandle,
    IntelligencePipeline,
    IntelligencePipelineConfig,
    IntelligenceRunError,
    IntelligenceRunResult,
)

# Recovery / Resume Layer (Phase 3B Task 5 Run 2) — persistence-aware
# resume and replay around IntelligencePipeline. The orchestrator
# remains the source of truth; this layer only *observes* and
# *wraps* it.
from phase3.pipeline.recovery import (  # noqa: E402
    FailureCategory,
    RecoveryConfig,
    RecoveryManager,
    RecoveryResult,
    RunState,
    Stage,
    StageAttempt,
    classify_failure,
)

# Report / Export Layer (Phase 3B Task 5 Run 3) — deterministic JSON +
# Markdown export of IntelligenceRunResult / RecoveryResult envelopes.
# Pure presentation layer; never reads from a scorer, signal store, or
# graph store directly. Reuses ``.to_dict()`` views.
from phase3.pipeline.reporting import (  # noqa: E402
    ReportArtifact,
    ReportConfig,
    ReportExportError,
    SummaryStatistics,
    build_json_export,
    build_recovery_json_export,
    build_summary_statistics,
    export_report,
    render_markdown_report,
    render_recovery_markdown_report,
)

# Shadow Run / Decision Replay (Phase 4 Task 4 Run 1) — read-only
# comparison of a recorded pipeline artifact against a replay run.
# Never writes to production DB; never schedules anything; never
# mutates the input artifact.
from phase3.pipeline.shadow_run import (  # noqa: E402
    SCHEMA_VERSION as SHADOW_RUN_SCHEMA_VERSION,
    ShadowComparison,
    ShadowDecision,
    ShadowRunConfig,
    ShadowRunError,
    ShadowRunResult,
    run_shadow,
)

__all__ = [
    "LoadedSignals",
    "InputDimension",
    "InputBundle",
    "SnapshotWriter",
    "SnapshotWriterConfig",
    "GraphWriter",
    "GraphWriteResult",
    "GraphWriterStore",
    "make_source_node_id",
    "make_signal_node_id",
    "make_score_node_id",
    "make_entity_node_id",
    "attach_evidence_metadata",
    "evidence_summary",
    "metadata_has_evidence",
    "trace_warnings_only",
    "IntelligencePipeline",
    "IntelligencePipelineConfig",
    "IntelligenceRunResult",
    "IntelligenceRunError",
    "EvidenceQueryHandle",
    "Stage",
    "FailureCategory",
    "RecoveryConfig",
    "RunState",
    "RecoveryResult",
    "StageAttempt",
    "RecoveryManager",
    "classify_failure",
    "ReportConfig",
    "ReportArtifact",
    "SummaryStatistics",
    "ReportExportError",
    "build_summary_statistics",
    "build_json_export",
    "build_recovery_json_export",
    "render_markdown_report",
    "render_recovery_markdown_report",
    "export_report",
    # Shadow Run / Decision Replay (Phase 4 Task 4 Run 1)
    "SHADOW_RUN_SCHEMA_VERSION",
    "ShadowRunConfig",
    "ShadowDecision",
    "ShadowComparison",
    "ShadowRunResult",
    "ShadowRunError",
    "run_shadow",
]
