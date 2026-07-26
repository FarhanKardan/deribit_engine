from engine.types import is_inf, safe_rr, to_float_or_none


def test_is_inf():
    assert is_inf("inf") is True
    assert is_inf(5.0) is False
    assert is_inf(0.0) is False


def test_to_float_or_none():
    assert to_float_or_none("inf") is None
    assert to_float_or_none(5.0) == 5.0


def test_safe_rr_both_inf():
    assert safe_rr("inf", "inf") == "inf"


def test_safe_rr_profit_inf_only():
    assert safe_rr("inf", 0.05) == "inf"


def test_safe_rr_loss_inf_only():
    assert safe_rr(0.05, "inf") == 0.0


def test_safe_rr_normal_ratio():
    assert safe_rr(0.10, 0.05) == 2.0


def test_safe_rr_zero_loss_positive_profit_is_inf():
    assert safe_rr(0.10, 0.0) == "inf"


def test_safe_rr_zero_loss_zero_profit_is_none():
    assert safe_rr(0.0, 0.0) is None
