from datetime import date

import pytest

import schedule


def ob(**kw):
    base = {
        "schedule_type": "Continuous",
        "amount": 1000.0,
        "total_amount": 0.0,
        "amount_paid": 0.0,
        "duration": 0,
        "frequency": "Monthly",
        "day_of_month": 0,
        "start_date": "2026-01-15",
        "due_date": "",
    }
    base.update(kw)
    return base


def test_exact_date_returns_its_due_date():
    got = schedule.next_due_date(ob(schedule_type="Exact Date", due_date="2026-03-10"), date(2026, 3, 1))
    assert got == date(2026, 3, 10)


def test_exact_date_without_due_date_returns_none():
    assert schedule.next_due_date(ob(schedule_type="Exact Date", due_date=""), date(2026, 3, 1)) is None


def test_exact_date_accepts_a_plain_dict_not_a_row():
    """Regression: bug #2. app.py:899 called .get() on a sqlite3.Row."""
    got = schedule.next_due_date(ob(schedule_type="Exact Date", due_date="2026-03-10"), date(2026, 3, 1))
    assert got == date(2026, 3, 10)


def test_row_like_object_raises_rather_than_silently_failing():
    class RowLike:
        def __getitem__(self, k):
            raise KeyError(k)

    with pytest.raises(TypeError):
        schedule.next_due_date(RowLike(), date(2026, 3, 1))


def test_installment_first_payment_is_the_start_date():
    got = schedule.next_due_date(
        ob(schedule_type="Installment", total_amount=12000.0, duration=12, amount=1000.0, amount_paid=0.0),
        date(2026, 1, 1),
    )
    assert got == date(2026, 1, 15)


def test_installment_advances_one_month_per_payment():
    got = schedule.next_due_date(
        ob(schedule_type="Installment", total_amount=12000.0, duration=12, amount=1000.0, amount_paid=3000.0),
        date(2026, 4, 1),
    )
    assert got == date(2026, 4, 15)


def test_installment_fully_paid_returns_none():
    got = schedule.next_due_date(
        ob(schedule_type="Installment", total_amount=12000.0, duration=12, amount=1000.0, amount_paid=12000.0),
        date(2027, 1, 1),
    )
    assert got is None


def test_installment_clamps_day_31_to_28():
    got = schedule.next_due_date(
        ob(schedule_type="Installment", start_date="2026-01-31", total_amount=2000.0,
           duration=2, amount=1000.0, amount_paid=1000.0),
        date(2026, 2, 1),
    )
    assert got == date(2026, 2, 28)


def test_continuous_daily_advances_by_days():
    got = schedule.next_due_date(
        ob(frequency="Daily", amount=50.0, amount_paid=150.0, start_date="2026-01-01"),
        date(2026, 1, 10),
    )
    assert got == date(2026, 1, 4)


def test_continuous_weekly_advances_by_weeks():
    got = schedule.next_due_date(
        ob(frequency="Weekly", amount=500.0, amount_paid=1000.0, start_date="2026-01-01"),
        date(2026, 2, 1),
    )
    assert got == date(2026, 1, 15)


def test_continuous_monthly_uses_day_of_month():
    got = schedule.next_due_date(
        ob(frequency="Monthly", amount=1000.0, amount_paid=2000.0, day_of_month=5, start_date="2026-01-20"),
        date(2026, 4, 1),
    )
    assert got == date(2026, 3, 5)


def test_continuous_monthly_rolls_over_the_year():
    got = schedule.next_due_date(
        ob(frequency="Monthly", amount=1000.0, amount_paid=11000.0, day_of_month=10, start_date="2026-01-10"),
        date(2026, 12, 1),
    )
    assert got == date(2026, 12, 10)


def test_zero_amount_does_not_divide_by_zero():
    assert schedule.periods_elapsed(ob(amount=0.0, amount_paid=500.0), date(2026, 6, 1)) == 0


def test_missing_start_date_falls_back_to_today():
    got = schedule.next_due_date(ob(start_date="", frequency="Daily", amount=10.0, amount_paid=0.0), date(2026, 5, 5))
    assert got == date(2026, 5, 5)


def test_malformed_start_date_returns_none_and_does_not_raise():
    assert schedule.next_due_date(ob(start_date="not-a-date"), date(2026, 5, 5)) is None


def test_timestamp_start_date_is_truncated_to_ten_chars():
    got = schedule.next_due_date(
        ob(start_date="2026-01-15 08:30:00", frequency="Daily", amount=10.0, amount_paid=0.0),
        date(2026, 1, 20),
    )
    assert got == date(2026, 1, 15)


def test_is_recurring_classifies_the_three_schedule_types():
    assert schedule.is_recurring(ob(schedule_type="Continuous")) is True
    assert schedule.is_recurring(ob(schedule_type="Installment")) is True
    assert schedule.is_recurring(ob(schedule_type="Exact Date")) is False


def test_period_labels_cover_every_frequency():
    assert schedule.PERIOD_LABELS["Daily"] == "days"
    assert schedule.PERIOD_LABELS["Weekly"] == "weeks"
    assert schedule.PERIOD_LABELS["Monthly"] == "months"


# ── periods_overdue: how far behind a bill actually is ──────────────────────
#
# Pulled forward from Phase 2. Paying one period advances next_due by one
# period, which can still be in the past -- so a bill stays Pending and the
# user has no way to tell whether the app is broken or they simply owe more.


def test_nothing_overdue_when_the_next_due_date_is_in_the_future():
    got = schedule.periods_overdue(
        ob(frequency="Monthly", amount=1000.0, amount_paid=0.0,
           day_of_month=5, start_date="2026-10-05"), date(2026, 9, 20))
    assert got == 0


def test_one_period_overdue_when_due_today():
    got = schedule.periods_overdue(
        ob(frequency="Monthly", amount=1000.0, amount_paid=0.0,
           day_of_month=20, start_date="2026-09-20"), date(2026, 9, 20))
    assert got == 1


def test_two_periods_overdue_matches_the_real_royal_internet_case():
    """next_due 2026-08-05, today 2026-09-20: August and September are both
    owed, October is not yet."""
    got = schedule.periods_overdue(
        ob(frequency="Monthly", amount=1399.0, amount_paid=1399.0 * 31,
           day_of_month=5, start_date="2024-01-05"), date(2026, 9, 20))
    assert got == 2


def test_daily_counts_every_missed_day():
    got = schedule.periods_overdue(
        ob(frequency="Daily", amount=50.0, amount_paid=0.0,
           start_date="2026-09-15"), date(2026, 9, 20))
    assert got == 6


def test_weekly_counts_every_missed_week():
    got = schedule.periods_overdue(
        ob(frequency="Weekly", amount=500.0, amount_paid=0.0,
           start_date="2026-08-30"), date(2026, 9, 20))
    assert got == 4


def test_installment_never_reports_more_than_the_remaining_term():
    got = schedule.periods_overdue(
        ob(schedule_type="Installment", total_amount=6000.0, duration=6,
           amount=1000.0, amount_paid=5000.0, start_date="2025-01-15"),
        date(2026, 9, 20))
    assert got == 1, "reported more overdue periods than remain in the term"


def test_a_fully_paid_installment_is_not_overdue():
    got = schedule.periods_overdue(
        ob(schedule_type="Installment", total_amount=6000.0, duration=6,
           amount=1000.0, amount_paid=6000.0, start_date="2025-01-15"),
        date(2026, 9, 20))
    assert got == 0


def test_an_overdue_exact_date_counts_once():
    got = schedule.periods_overdue(
        ob(schedule_type="Exact Date", due_date="2026-05-09"), date(2026, 9, 20))
    assert got == 1


def test_a_future_exact_date_is_not_overdue():
    got = schedule.periods_overdue(
        ob(schedule_type="Exact Date", due_date="2026-12-09"), date(2026, 9, 20))
    assert got == 0


def test_a_malformed_obligation_reports_nothing_overdue():
    assert schedule.periods_overdue(ob(start_date="not-a-date"), date(2026, 9, 20)) == 0


def test_catchup_amount_is_the_periods_owed_times_the_period_amount():
    o = ob(frequency="Monthly", amount=1399.0, amount_paid=1399.0 * 31,
           day_of_month=5, start_date="2024-01-05")
    assert schedule.catchup_amount(o, date(2026, 9, 20)) == 2798.0


def test_catchup_amount_uses_the_monthly_figure_for_an_installment():
    o = ob(schedule_type="Installment", total_amount=6000.0, duration=6,
           amount=1000.0, amount_paid=3000.0, start_date="2026-01-15")
    assert schedule.catchup_amount(o, date(2026, 9, 20)) == 3000.0


# ── Phase 2: drift tolerance, rebase, status rule, schedule ─────────────────

def test_three_rounded_instalments_count_as_three_periods():
    """5000 over 3 is 1666.67 a month; paying 1666.66 three times is 4999.98,
    and int(4999.98 / 1666.67) == 2 left the last month unpaid forever."""
    o = ob(schedule_type="Installment", total_amount=5000.0, duration=3,
           amount=1666.67, amount_paid=4999.98, start_date="2026-01-10")
    assert schedule.periods_elapsed(o, date(2026, 6, 1)) == 3
    assert schedule.next_due_date(o, date(2026, 6, 1)) is None


def test_tolerance_is_one_centavo_per_period_not_more():
    o = ob(frequency="Monthly", amount=1000.0, amount_paid=1999.90)
    assert schedule.periods_elapsed(o, date(2026, 6, 1)) == 1


def test_rebase_preserves_periods_already_paid_at_the_old_amount():
    """Twelve months paid at 1,000. The bill rises to 1,200. History must
    still say twelve months, not ten."""
    o = ob(frequency="Monthly", amount=1000.0, amount_paid=12000.0, start_date="2025-01-05")
    base = schedule.rebase(o, date(2026, 1, 20))
    assert base == {"period_base": 12, "paid_base": 12000.0}
    o.update(base, amount=1200.0)
    assert schedule.periods_elapsed(o, date(2026, 1, 20)) == 12
    o["amount_paid"] = 12000.0 + 1200.0
    assert schedule.periods_elapsed(o, date(2026, 2, 20)) == 13


def test_rebase_carries_a_partial_payment_into_the_new_amount():
    o = ob(frequency="Monthly", amount=1000.0, amount_paid=2500.0, start_date="2026-01-05")
    base = schedule.rebase(o, date(2026, 3, 1))
    assert base == {"period_base": 2, "paid_base": 2000.0}
    o.update(base, amount=1200.0)
    assert schedule.period_progress(o, date(2026, 3, 1)) == (500.0, 1200.0)


def test_rebase_is_cumulative_across_two_edits():
    o = ob(frequency="Monthly", amount=1000.0, amount_paid=3000.0, start_date="2026-01-05")
    o.update(schedule.rebase(o, date(2026, 4, 1)), amount=1500.0)
    o["amount_paid"] = 3000.0 + 3000.0              # two more at 1,500
    o.update(schedule.rebase(o, date(2026, 6, 1)), amount=500.0)
    assert schedule.periods_elapsed(o, date(2026, 6, 1)) == 5
    o["amount_paid"] += 500.0
    assert schedule.periods_elapsed(o, date(2026, 7, 1)) == 6


def test_period_progress_reports_a_partial_payment():
    o = ob(frequency="Monthly", amount=1000.0, amount_paid=2400.0)
    assert schedule.period_progress(o, date(2026, 6, 1)) == (400.0, 1000.0)


def test_period_progress_is_zero_on_a_period_boundary():
    o = ob(frequency="Monthly", amount=1000.0, amount_paid=2000.0)
    assert schedule.period_progress(o, date(2026, 6, 1)) == (0.0, 1000.0)


# status_for(ob, today, lead_days)

def test_recurring_paid_ahead_is_completed_until_lead_days_before_due():
    o = ob(frequency="Monthly", amount=500.0, amount_paid=500.0,
           day_of_month=5, start_date="2026-10-05")            # next due Nov 5
    assert schedule.status_for(o, date(2026, 10, 20), 3) == "Paid"
    assert schedule.status_for(o, date(2026, 11, 1), 3) == "Paid"
    assert schedule.status_for(o, date(2026, 11, 2), 3) == "Pending"   # 3 days out
    assert schedule.status_for(o, date(2026, 11, 6), 3) == "Pending"   # overdue


def test_lead_days_is_configurable():
    o = ob(frequency="Monthly", amount=500.0, amount_paid=500.0,
           day_of_month=5, start_date="2026-10-05")
    assert schedule.status_for(o, date(2026, 10, 29), 7) == "Pending"
    assert schedule.status_for(o, date(2026, 10, 29), 3) == "Paid"


def test_paying_this_months_instalment_completes_an_installment_until_next_month():
    """Before Phase 2 an Installment stayed Pending until the whole loan was
    paid, so paying the current month never moved it to Completed."""
    o = ob(schedule_type="Installment", total_amount=6000.0, duration=6,
           amount=1000.0, amount_paid=2000.0, start_date="2026-09-15")  # next due Nov 15
    assert schedule.status_for(o, date(2026, 10, 20), 3) == "Paid"
    assert schedule.status_for(o, date(2026, 11, 13), 3) == "Pending"


def test_a_fully_paid_installment_stays_completed():
    o = ob(schedule_type="Installment", total_amount=6000.0, duration=6,
           amount=1000.0, amount_paid=6000.0, start_date="2026-01-15")
    assert schedule.status_for(o, date(2026, 12, 31), 7) == "Paid"


def test_exact_date_is_one_time_and_ignores_lead_days():
    paid = ob(schedule_type="Exact Date", due_date="2026-12-01", amount=800.0, amount_paid=800.0)
    unpaid = ob(schedule_type="Exact Date", due_date="2026-12-01", amount=800.0, amount_paid=0.0)
    assert schedule.status_for(paid, date(2026, 11, 30), 3) == "Paid"
    assert schedule.status_for(unpaid, date(2026, 10, 1), 3) == "Pending"


# schedule_rows(ob, today, count)

def test_installment_schedule_lists_every_period_with_its_state():
    o = ob(schedule_type="Installment", total_amount=3000.0, duration=3,
           amount=1000.0, amount_paid=1000.0, start_date="2026-09-15")
    rows = schedule.schedule_rows(o, date(2026, 10, 1))
    assert [r["number"] for r in rows] == [1, 2, 3]
    assert [r["paid"] for r in rows] == [True, False, False]
    assert rows[1]["due"] == date(2026, 10, 15)
    assert rows[1]["amount"] == 1000.0


def test_continuous_schedule_lists_the_next_six_unpaid_periods():
    o = ob(frequency="Monthly", amount=500.0, amount_paid=1000.0,
           day_of_month=5, start_date="2026-08-05")
    rows = schedule.schedule_rows(o, date(2026, 10, 1))
    assert len(rows) == 6
    assert rows[0]["due"] == date(2026, 10, 5) and rows[0]["paid"] is False
    assert rows[-1]["due"] == date(2027, 3, 5)


def test_exact_date_has_no_schedule_rows():
    assert schedule.schedule_rows(ob(schedule_type="Exact Date", due_date="2026-12-01"),
                                  date(2026, 10, 1)) == []
