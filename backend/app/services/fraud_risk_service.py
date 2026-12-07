from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal, TypedDict

from sqlalchemy.orm import Session

from app.services.fraud_feature_service import (
    AmountDeviation,
    EntityFraudFeatures,
    TransactionFraudFeatures,
    get_transaction_fraud_features,
)


RiskLevel = Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"]

_FEATURE_WEIGHTS = {
    "customer_transaction_velocity": 20,
    "unusual_transaction_amount": 20,
    "failed_attempts_and_retries": 20,
    "rapid_payment_attempts": 15,
    "refund_behavior": 15,
    "merchant_anomalies": 10,
}

_VELOCITY_POINTS = (8, 14, 20)
_AMOUNT_DEVIATION_POINTS = (5, 8, 10)
_FAILED_ATTEMPT_POINTS = (4, 8, 12)
_RETRY_POINTS = (2, 4, 8)
_RAPID_ATTEMPT_POINTS = (5, 10, 15)
_REFUND_RATIO_POINTS = (4, 7, 10)
_REFUND_FREQUENCY_POINTS = (3, 5)
_MERCHANT_FAILURE_RATE_POINTS = (4, 7)
_MERCHANT_REFUND_RATIO_POINTS = (3, 6)


@dataclass(frozen=True)
class RiskScoringThresholds:
    """Configurable starting thresholds; weights and points remain fixed.

    Velocity thresholds (5m/1h/24h) are 3/5/8, 10/20/40 and
    50/100/200 transactions, awarding 8/14/20 points at the highest matched
    tier. Amount deviation uses absolute z-scores of 2/3/4 (5/8/10 points
    per entity); a zero-variance baseline uses a relative deviation of 2x.
    Amount and refund ratios are evaluated only for the transaction currency.

    Failed-attempt and retry thresholds are each 1/3/5, awarding 4/8/12 and
    2/4/8 points. Rapid transaction attempts are 2/3/4 (5/10/15 points),
    with 5 recent attempts across other customer transactions adding up to
    five more points within that indicator's cap.

    Customer refund amount ratios of 10/25/50% award 4/7/10 points, while
    refund frequencies of 0.5/1.0 per payment award 3/5. Merchant failure
    ratios of 20/50% award 4/7 points and merchant refund ratios of 10/25%
    award 3/6. The minimum history fields suppress scoring when these
    baselines are too small; they do not assign points by themselves.
    """

    minimum_amount_history: int = 3
    minimum_refund_history: int = 5
    minimum_merchant_activity: int = 5
    customer_velocity_5m: tuple[int, int, int] = (3, 5, 8)
    customer_velocity_1h: tuple[int, int, int] = (10, 20, 40)
    customer_velocity_24h: tuple[int, int, int] = (50, 100, 200)
    amount_z_scores: tuple[Decimal, Decimal, Decimal] = (
        Decimal("2"),
        Decimal("3"),
        Decimal("4"),
    )
    zero_variance_relative_deviation: Decimal = Decimal("2")
    failed_attempt_counts: tuple[int, int, int] = (1, 3, 5)
    retry_counts: tuple[int, int, int] = (1, 3, 5)
    rapid_transaction_attempt_counts: tuple[int, int, int] = (2, 3, 4)
    rapid_customer_attempt_count: int = 5
    refund_amount_ratios: tuple[Decimal, Decimal, Decimal] = (
        Decimal("0.10"),
        Decimal("0.25"),
        Decimal("0.50"),
    )
    refund_frequencies: tuple[Decimal, Decimal] = (
        Decimal("0.5"),
        Decimal("1"),
    )
    merchant_failure_rates: tuple[Decimal, Decimal] = (
        Decimal("0.20"),
        Decimal("0.50"),
    )
    merchant_refund_ratios: tuple[Decimal, Decimal] = (
        Decimal("0.10"),
        Decimal("0.25"),
    )

    def __post_init__(self) -> None:
        if min(
            self.minimum_amount_history,
            self.minimum_refund_history,
            self.minimum_merchant_activity,
            self.rapid_customer_attempt_count,
        ) < 1:
            raise ValueError("history and activity thresholds must be positive")

        for values, expected_length in (
            (self.customer_velocity_5m, 3),
            (self.customer_velocity_1h, 3),
            (self.customer_velocity_24h, 3),
            (self.amount_z_scores, 3),
            (self.failed_attempt_counts, 3),
            (self.retry_counts, 3),
            (self.rapid_transaction_attempt_counts, 3),
            (self.refund_amount_ratios, 3),
            (self.refund_frequencies, 2),
            (self.merchant_failure_rates, 2),
            (self.merchant_refund_ratios, 2),
        ):
            if len(values) != expected_length or any(value <= 0 for value in values):
                raise ValueError("scoring thresholds must be positive and complete")
            if any(left >= right for left, right in zip(values, values[1:])):
                raise ValueError("scoring thresholds must be strictly increasing")

        if self.zero_variance_relative_deviation <= 0:
            raise ValueError("zero-variance deviation threshold must be positive")


DEFAULT_THRESHOLDS = RiskScoringThresholds()


class FeatureContribution(TypedDict):
    points: int
    maximum_points: int
    reasons: list[str]


class FraudRiskAssessment(TypedDict):
    transaction_id: int
    risk_score: int
    risk_level: RiskLevel
    feature_contributions: dict[str, FeatureContribution]
    reasons: list[str]
    unavailable_features: list[str]
    scoring_reference_timestamp: datetime


def _points_for_threshold(
    value: int | Decimal,
    thresholds: tuple[int, ...] | tuple[Decimal, ...],
    points: tuple[int, ...],
) -> int:
    for threshold, score in reversed(tuple(zip(thresholds, points))):
        if value >= threshold:
            return score
    return 0


def _risk_level(score: int) -> RiskLevel:
    if score < 30:
        return "LOW"
    if score < 60:
        return "MEDIUM"
    if score < 80:
        return "HIGH"
    return "CRITICAL"


def _amount_deviation_points(
    entity: str,
    deviation: AmountDeviation,
    thresholds: RiskScoringThresholds,
    unavailable: set[str],
) -> tuple[int, list[str]]:
    sample_count = deviation["sample_count"]
    if sample_count < thresholds.minimum_amount_history:
        unavailable.add(
            f"{entity} amount deviation "
            f"(requires {thresholds.minimum_amount_history} prior "
            f"same-currency transactions; found {sample_count})"
        )
        return 0, []

    z_score = deviation["z_score"]
    if z_score is not None:
        points = _points_for_threshold(
            abs(z_score),
            thresholds.amount_z_scores,
            _AMOUNT_DEVIATION_POINTS,
        )
        if points:
            return points, [
                f"{entity.capitalize()} amount is {abs(z_score):.2f} "
                f"historical standard deviations from its same-currency "
                f"mean; +{points} points."
            ]
        return 0, []

    mean = deviation["historical_mean"]
    absolute_deviation = deviation["absolute_deviation"]
    standard_deviation = deviation["standard_deviation"]
    if (
        mean is not None
        and absolute_deviation is not None
        and standard_deviation == 0
        and mean != 0
        and absolute_deviation / abs(mean)
        >= thresholds.zero_variance_relative_deviation
    ):
        points = _AMOUNT_DEVIATION_POINTS[-1]
        return points, [
            f"{entity.capitalize()} amount differs from a zero-variance "
            f"same-currency baseline by at least "
            f"{thresholds.zero_variance_relative_deviation}x; "
            f"+{points} points."
        ]
    return 0, []


def _score_features(
    features: TransactionFraudFeatures,
    thresholds: RiskScoringThresholds,
) -> FraudRiskAssessment:
    unavailable: set[str] = set()
    contributions: dict[str, FeatureContribution] = {
        name: {
            "points": 0,
            "maximum_points": maximum,
            "reasons": [],
        }
        for name, maximum in _FEATURE_WEIGHTS.items()
    }

    customer: EntityFraudFeatures = features["customer"]
    merchant: EntityFraudFeatures = features["merchant"]

    velocity_points = 0
    velocity_reasons: list[str] = []
    for window, window_thresholds in (
        ("5m", thresholds.customer_velocity_5m),
        ("1h", thresholds.customer_velocity_1h),
        ("24h", thresholds.customer_velocity_24h),
    ):
        count = customer["transaction_windows"][window]["transaction_count"]
        points = _points_for_threshold(
            count,
            window_thresholds,
            _VELOCITY_POINTS,
        )
        if points > velocity_points:
            velocity_points = points
            velocity_reasons = [
                f"Customer had {count} prior transactions in the trailing "
                f"{window} window; +{points} points."
            ]
    contributions["customer_transaction_velocity"]["points"] = velocity_points
    contributions["customer_transaction_velocity"]["reasons"] = velocity_reasons

    amount_points = 0
    amount_reasons: list[str] = []
    for entity, entity_features in (
        ("customer", customer),
        ("merchant", merchant),
    ):
        points, reasons = _amount_deviation_points(
            entity,
            entity_features["historical_amount_deviation"],
            thresholds,
            unavailable,
        )
        amount_points += points
        amount_reasons.extend(reasons)
    amount_points = min(
        amount_points,
        _FEATURE_WEIGHTS["unusual_transaction_amount"],
    )
    contributions["unusual_transaction_amount"]["points"] = amount_points
    contributions["unusual_transaction_amount"]["reasons"] = amount_reasons

    failed_points = _points_for_threshold(
        customer["recent_failed_provider_attempt_count"],
        thresholds.failed_attempt_counts,
        _FAILED_ATTEMPT_POINTS,
    )
    retry_points = _points_for_threshold(
        customer["recent_retry_count"],
        thresholds.retry_counts,
        _RETRY_POINTS,
    )
    failure_reasons = []
    if failed_points:
        failure_reasons.append(
            f"Customer had "
            f"{customer['recent_failed_provider_attempt_count']} failed "
            f"provider attempts in the trailing 24 hours; "
            f"+{failed_points} points."
        )
    if retry_points:
        failure_reasons.append(
            f"Customer had {customer['recent_retry_count']} retries in the "
            f"trailing 24 hours; +{retry_points} points."
        )
    contributions["failed_attempts_and_retries"]["points"] = min(
        failed_points + retry_points,
        _FEATURE_WEIGHTS["failed_attempts_and_retries"],
    )
    contributions["failed_attempts_and_retries"]["reasons"] = failure_reasons

    transaction_attempts = features["transaction_attempt_count_5m"]
    rapid_points = _points_for_threshold(
        transaction_attempts,
        thresholds.rapid_transaction_attempt_counts,
        _RAPID_ATTEMPT_POINTS,
    )
    rapid_reasons = []
    if rapid_points:
        rapid_reasons.append(
            f"Transaction had {transaction_attempts} attempts in the trailing "
            f"5 minutes; +{rapid_points} points."
        )
    customer_attempts = customer["attempt_count_5m"]
    if customer_attempts >= thresholds.rapid_customer_attempt_count:
        added_points = min(
            5,
            _FEATURE_WEIGHTS["rapid_payment_attempts"] - rapid_points,
        )
        if added_points:
            rapid_points += added_points
            rapid_reasons.append(
                f"Customer had {customer_attempts} attempts across other "
                f"transactions in the trailing 5 minutes; +{added_points} "
                f"points."
            )
    contributions["rapid_payment_attempts"]["points"] = min(
        rapid_points,
        _FEATURE_WEIGHTS["rapid_payment_attempts"],
    )
    contributions["rapid_payment_attempts"]["reasons"] = rapid_reasons

    refund_history = customer["refund_history"]
    refund_points = 0
    refund_reasons = []
    if refund_history["prior_payment_count"] < thresholds.minimum_refund_history:
        unavailable.add(
            "customer refund frequency "
            f"(requires {thresholds.minimum_refund_history} prior payments; "
            f"found {refund_history['prior_payment_count']})"
        )
    else:
        frequency = refund_history["refunds_per_payment"]
        frequency_points = _points_for_threshold(
            frequency,
            thresholds.refund_frequencies,
            _REFUND_FREQUENCY_POINTS,
        )
        if frequency_points:
            refund_points += frequency_points
            refund_reasons.append(
                f"Customer has {frequency:.2f} refunds per prior payment; "
                f"+{frequency_points} points."
            )

    customer_currency_history = customer["historical_amount_deviation"][
        "sample_count"
    ]
    if customer_currency_history < thresholds.minimum_refund_history:
        unavailable.add(
            "customer successful-refund ratio "
            f"(requires {thresholds.minimum_refund_history} prior "
            f"{features['currency']} payments; found "
            f"{customer_currency_history})"
        )
    else:
        amount_ratio = refund_history[
            "successful_refund_amount_ratio_by_currency"
        ].get(features["currency"])
        if amount_ratio is None:
            unavailable.add(
                f"customer successful-refund ratio for {features['currency']} "
                "(no prior payments in this currency)"
            )
        else:
            ratio_points = _points_for_threshold(
                amount_ratio,
                thresholds.refund_amount_ratios,
                _REFUND_RATIO_POINTS,
            )
            if ratio_points:
                refund_points += ratio_points
                refund_reasons.append(
                    f"Customer's successful refunded amount is "
                    f"{amount_ratio:.1%} of prior payment amount in "
                    f"{features['currency']}; +{ratio_points} points."
                )
    contributions["refund_behavior"]["points"] = min(
        refund_points,
        _FEATURE_WEIGHTS["refund_behavior"],
    )
    contributions["refund_behavior"]["reasons"] = refund_reasons

    merchant_window_count = merchant["transaction_windows"]["24h"][
        "transaction_count"
    ]
    merchant_points = 0
    merchant_reasons = []
    if merchant_window_count < thresholds.minimum_merchant_activity:
        unavailable.add(
            "merchant recent failure rate "
            f"(requires {thresholds.minimum_merchant_activity} prior "
            f"transactions in 24 hours; found {merchant_window_count})"
        )
    else:
        merchant_failure_rate = (
            Decimal(merchant["recent_failed_provider_attempt_count"])
            / Decimal(merchant_window_count)
        )
        failure_rate_points = _points_for_threshold(
            merchant_failure_rate,
            thresholds.merchant_failure_rates,
            _MERCHANT_FAILURE_RATE_POINTS,
        )
        if failure_rate_points:
            added_points = min(
                failure_rate_points,
                _FEATURE_WEIGHTS["merchant_anomalies"] - merchant_points,
            )
            merchant_points += added_points
            merchant_reasons.append(
                f"Merchant's recent failed-attempt count is "
                f"{merchant_failure_rate:.1%} of its 24-hour transaction "
                f"count; +{added_points} points."
            )

    merchant_refund_history = merchant["refund_history"]
    merchant_currency_history = merchant["historical_amount_deviation"][
        "sample_count"
    ]
    if merchant_currency_history < thresholds.minimum_refund_history:
        unavailable.add(
            "merchant refund ratio "
            f"(requires {thresholds.minimum_refund_history} prior "
            f"{features['currency']} payments; found "
            f"{merchant_currency_history})"
        )
    else:
        merchant_refund_ratio = (
            merchant_refund_history[
                "successful_refund_amount_ratio_by_currency"
            ].get(features["currency"])
        )
        if merchant_refund_ratio is None:
            unavailable.add(
                f"merchant successful-refund ratio for {features['currency']} "
                "(no prior payments in this currency)"
            )
        else:
            merchant_refund_points = _points_for_threshold(
                merchant_refund_ratio,
                thresholds.merchant_refund_ratios,
                _MERCHANT_REFUND_RATIO_POINTS,
            )
            if merchant_refund_points:
                added_points = min(
                    merchant_refund_points,
                    _FEATURE_WEIGHTS["merchant_anomalies"] - merchant_points,
                )
                if added_points:
                    merchant_points += added_points
                    merchant_reasons.append(
                        f"Merchant's successful refunded amount is "
                        f"{merchant_refund_ratio:.1%} of prior payment amount "
                        f"in {features['currency']}; +{added_points} points."
                    )

    contributions["merchant_anomalies"]["points"] = min(
        merchant_points,
        _FEATURE_WEIGHTS["merchant_anomalies"],
    )
    contributions["merchant_anomalies"]["reasons"] = merchant_reasons

    for contribution in contributions.values():
        contribution["points"] = max(
            0,
            min(contribution["points"], contribution["maximum_points"]),
        )
    reasons = [
        reason
        for contribution in contributions.values()
        for reason in contribution["reasons"]
    ]
    risk_score = max(
        0,
        min(
            100,
            sum(item["points"] for item in contributions.values()),
        ),
    )
    return {
        "transaction_id": features["transaction_id"],
        "risk_score": risk_score,
        "risk_level": _risk_level(risk_score),
        "feature_contributions": contributions,
        "reasons": reasons,
        "unavailable_features": sorted(unavailable),
        "scoring_reference_timestamp": features["reference_timestamp"],
    }


def calculate_transaction_fraud_risk(
    db: Session,
    transaction_id: int,
    reference_timestamp: datetime,
    thresholds: RiskScoringThresholds = DEFAULT_THRESHOLDS,
) -> FraudRiskAssessment:
    """Calculate an explainable analytics-only score; never mutates payments."""
    features: TransactionFraudFeatures = get_transaction_fraud_features(
        db,
        transaction_id,
        reference_timestamp,
    )
    return _score_features(features, thresholds)
