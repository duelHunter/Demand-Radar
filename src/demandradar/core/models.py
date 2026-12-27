"""Shared vocabulary. SQL CHECK constraints in migrations must match these enums."""

from __future__ import annotations

from enum import StrEnum


class ClaimKind(StrEnum):
    EXPLICIT_DEMAND = "explicit_demand"
    IMPLICIT_DEMAND = "implicit_demand"
    WTP_DIRECT = "wtp_direct"          # "I'd pay", a stated price
    WTP_SPEND = "wtp_spend"            # already pays for a workaround
    WTP_MARKET = "wtp_market"          # paid competitors with real users
    WTP_COST = "wtp_cost"              # cost of the problem (time, revenue)
    COMPETITOR_MENTION = "competitor_mention"
    COUNTER_EVIDENCE = "counter_evidence"


# Claims that show someone wants the thing. Used for independence counting, and the only kinds
# that may create an idea. WTP_MARKET is left out: a competitor's price shows that a paid
# market exists, not that one more person wants the product.
DEMAND_KINDS: frozenset[ClaimKind] = frozenset(
    {
        ClaimKind.EXPLICIT_DEMAND,
        ClaimKind.IMPLICIT_DEMAND,
        ClaimKind.WTP_DIRECT,
        ClaimKind.WTP_SPEND,
        ClaimKind.WTP_COST,
    }
)


class Stance(StrEnum):
    SUPPORTS = "supports"
    CONTRADICTS = "contradicts"


class BuyerType(StrEnum):
    INDIVIDUAL = "individual"
    PROFESSIONAL = "professional"
    BUSINESS = "business"


class PaymentStatus(StrEnum):
    PROVEN = "proven"
    LIKELY = "likely"
    UNPROVEN = "unproven"  # not found or not checked; never means "won't pay"


class ReviewAgent(StrEnum):
    ADVOCATE = "advocate"
    SKEPTIC = "skeptic"
    SCORER = "scorer"


class WorkStatus(StrEnum):
    PENDING = "pending"
    DONE = "done"
    FAILED = "failed"


class ItemFlag(StrEnum):
    VENDOR = "vendor"
    BOT = "bot"
