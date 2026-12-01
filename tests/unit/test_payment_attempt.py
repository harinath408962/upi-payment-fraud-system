import re

from app.models.payment_attempt import PaymentAttempt


def test_attempt_reference_has_automatic_uuid_default():
    column = PaymentAttempt.__table__.c.attempt_reference

    assert column.default is not None
    assert callable(column.default.arg)

    first_reference = column.default.arg(None)
    second_reference = column.default.arg(None)

    assert re.fullmatch(r"ATT-[0-9A-F]{32}", first_reference)
    assert re.fullmatch(r"ATT-[0-9A-F]{32}", second_reference)
    assert first_reference != second_reference


def test_attempt_reference_is_required_and_unique():
    column = PaymentAttempt.__table__.c.attempt_reference

    assert column.nullable is False
    assert column.unique is True
