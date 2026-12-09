import pytest

from app.money import kobo_to_naira_str, naira_to_kobo, percent_of


def test_naira_to_kobo():
    assert naira_to_kobo("600000") == 60_000_000
    assert naira_to_kobo("1500.50") == 150_050


def test_rejects_sub_kobo():
    with pytest.raises(ValueError):
        naira_to_kobo("10.999")


def test_percent_rounds_down():
    assert percent_of(60_000_000, 1000) == 6_000_000  # 10% of 600,000
    assert percent_of(1, 3333) == 0


def test_format():
    assert kobo_to_naira_str(150_050) == "1500.50"