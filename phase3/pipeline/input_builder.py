"""InputBuilder  map Signals to scorer input bundles.

The builder is responsible for turning normalized Signals (emitted by adapters
and weighted by the SignalEngine) into the per-dimension dictionaries used by
Macro/Industry/Company scorers. Run 1 (Task 3) only shapes inputs and collects
provenance; the scoring orchestration and persistence layers will arrive in
later runs.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from typing import Iterable

from phase3.datamodel import COMPANY_DIMENSIONS, INDUSTRY_DIMENSIONS, MACRO_DIMENSIONS
from phase3.datamodel.signals import Signal
from phase3.freshness_rollup import rollup_freshness
from phase3.pipeline import InputBundle, InputDimension

#: Metadata keys copied from a Signal into the bundle's per-signal
#: provenance. Deliberately narrow: these are the governance fields the
#: roll-up and any audit reader need, not the whole signal payload.
_FRESHNESS_KEYS: tuple[str, ...] = (
    "freshness_status",
    "freshness_age",
    "data_class",
    "source_date",
    "requested_date",
    "day_type",
)


def _freshness_provenance(signal: Signal) -> dict[str, object]:
    """Extract the freshness subset of a signal's metadata (may be empty)."""
    metadata = signal.metadata or {}
    return {
        key: metadata[key]
        for key in _FRESHNESS_KEYS
        if metadata.get(key) is not None
    }


@dataclass
class InputBuilderConfig:
    """Optional configuration for InputBuilder."""

    macro_dimensions: tuple[str, ...] = MACRO_DIMENSIONS
    industry_dimensions: tuple[str, ...] = INDUSTRY_DIMENSIONS
    company_dimensions: tuple[str, ...] = COMPANY_DIMENSIONS


class InputBuilder:
    """Builds scorer input bundles from raw signals."""

    def __init__(self, config: InputBuilderConfig | None = None) -> None:
        self._cfg = config or InputBuilderConfig()

    def build_macro(self, signals: Iterable[Signal], entity_id: str, date_bucket: str) -> InputBundle:
        dims = self._init_dimensions(self._cfg.macro_dimensions)
        for sig in signals:
            self._assign_macro_signal(sig, dims)
        warnings = self._finalize_dimensions(dims)
        return InputBundle(
            scorer_type="macro",
            entity_type="macro",
            entity_id=entity_id,
            date_bucket=date_bucket,
            dimensions=dims,
            warnings=warnings,
            freshness=self._rollup(dims),
        )

    def build_industry(
        self,
        signals: Iterable[Signal],
        industry_id: str,
        date_bucket: str,
    ) -> InputBundle:
        dims = self._init_dimensions(self._cfg.industry_dimensions)
        for sig in signals:
            self._assign_industry_signal(sig, dims)
        warnings = self._finalize_dimensions(dims)
        return InputBundle(
            scorer_type="industry",
            entity_type="industry",
            entity_id=industry_id,
            date_bucket=date_bucket,
            dimensions=dims,
            warnings=warnings,
            freshness=self._rollup(dims),
        )

    def build_company(
        self,
        signals: Iterable[Signal],
        company_id: str,
        date_bucket: str,
    ) -> InputBundle:
        dims = self._init_dimensions(self._cfg.company_dimensions)
        for sig in signals:
            self._assign_company_signal(sig, dims)
        warnings = self._finalize_dimensions(dims)
        return InputBundle(
            scorer_type="company",
            entity_type="company",
            entity_id=company_id,
            date_bucket=date_bucket,
            dimensions=dims,
            warnings=warnings,
            freshness=self._rollup(dims),
        )

    # ------------------------------------------------------------------
    def _init_dimensions(self, names: Iterable[str]) -> dict[str, InputDimension]:
        return {name: InputDimension() for name in names}

    def _assign_macro_signal(self, signal: Signal, dims: dict[str, InputDimension]) -> None:
        dim_map = {
            "gdp_yoy": "economic",
            "pmi": "economic",
            "unemployment_delta_pp": "economic",
            "retail_yoy": "economic",
            "fed_rate": "monetary",
            "dot_plot": "monetary",
            "cpi_yoy": "inflation",
            "core_cpi_yoy": "inflation",
            "yield_spread_pp": "rates",
            "real_rate": "rates",
            "rate_vol": "rates",
            "vix": "liquidity",
            "dxy": "liquidity",
            "m2_yoy": "liquidity",
            "credit_spread": "liquidity",
            "geopolitical_event": "geopolitics",
        }
        indicator = signal.signal_type
        if indicator in ("yield_spread", "yield_spread_pp"):
            # Both the history bridge and macro adapter emit the 10Y−2Y
            # spread in pp under the legacy key. Keep the original signal ID.
            if signal.unit != "pp" or not isfinite(signal.value):
                return
            indicator = "yield_spread_pp"
        dim = dim_map.get(indicator)
        if dim and dim in dims:
            self._append_value(dims[dim], signal, indicator=indicator)

    def _assign_industry_signal(self, signal: Signal, dims: dict[str, InputDimension]) -> None:
        dim_map = {
            "sector_relative_perf_5d": "rotation",
            "sector_relative_perf_20d": "rotation",
            "money_flow_proxy": "rotation",
            "rs_rating": "relative_strength",
            "industry_etf_momentum_1m": "relative_strength",
            "stock_breadth_pct": "relative_strength",
            "pmi_direction": "cyclicality",
            "book_to_bill": "cyclicality",
            "export_yoy": "cyclicality",
            "news_headline": "industry_news",
            "sentiment": "industry_news",
            "event_severity": "industry_news",
            "foreign_net_industry_total": "capital_flow",
            "prop_net_industry_total": "capital_flow",
        }
        dim = dim_map.get(signal.signal_type)
        # The scorer consumes z-scores. Raw T86 totals stay in signal_log.
        if dim == "capital_flow" and (
            signal.unit not in ("zscore", "z_score") or not isfinite(signal.value)
        ):
            return
        if dim and dim in dims:
            self._append_value(dims[dim], signal)

    def _assign_company_signal(self, signal: Signal, dims: dict[str, InputDimension]) -> None:
        dim_map = {
            "roe": "financial_quality",
            "roa": "financial_quality",
            "debt_equity": "financial_quality",
            "current_ratio": "financial_quality",
            "fcf": "financial_quality",
            "revenue_growth": "growth",
            "earnings_growth": "growth",
            "fcf_growth": "growth",
            "guidance": "growth",
            "gross_margin": "profitability",
            "operating_margin": "profitability",
            "net_margin": "profitability",
            "nim_growth": "profitability",
            "interest_spread": "profitability",
            "pe_ratio": "valuation",
            "pb_ratio": "valuation",
            "peg_ratio": "valuation",
            "dividend_yield": "valuation",
            "price_momentum_1m": "momentum",
            "price_momentum_3m": "momentum",
            "dist_from_52w_high": "momentum",
            "relative_to_market": "momentum",
            "beta": "risk",
            "debt_ratio": "risk",
            "earnings_volatility": "risk",
            "risk_event_count": "risk",
            "news_headline": "news_sentiment",
            "sentiment": "news_sentiment",
            "event_severity": "news_sentiment",
        }
        dim = dim_map.get(signal.signal_type)
        if dim and dim in dims:
            self._append_value(dims[dim], signal)

    def _append_value(
        self,
        dimension: InputDimension,
        signal: Signal,
        *,
        indicator: str | None = None,
    ) -> None:
        # SignalLoader supplies oldest first, with stable signal-ID tie breaking.
        indicator = indicator or signal.signal_type
        previous_id = dimension.value_signal_ids.get(indicator)
        if previous_id is not None:
            dimension.provenance.pop(previous_id, None)
        dimension.values[indicator] = signal.value
        dimension.value_signal_ids[indicator] = signal.signal_id
        dimension.signal_ids.append(signal.signal_id)
        provenance = _freshness_provenance(signal)
        if provenance:
            dimension.provenance[signal.signal_id] = provenance

    def _finalize_dimensions(self, dims: dict[str, InputDimension]) -> list[str]:
        warnings: list[str] = []
        for name, dim in dims.items():
            if not dim.values:
                warnings.append(f"dimension {name} has no signals; defaulting to neutral inputs")
        return warnings

    @staticmethod
    def _rollup(dims: dict[str, InputDimension]) -> dict[str, object]:
        """Summarize the signals supplying values to the scorer."""
        return rollup_freshness(
            (signal_id, dim.provenance.get(signal_id, {}))
            for dim in dims.values()
            for signal_id in dim.value_signal_ids.values()
        )


__all__ = ["InputBuilder", "InputBuilderConfig"]
