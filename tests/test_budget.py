from app.budget import available, check_rule, plan_topup

RULE = {"enabled": True, "threshold": 500, "amount": 1000, "daily_cap": 3000, "source": 1}


def test_topup_below_threshold():
    amount, why = plan_topup(RULE, 300, 0, 50000)
    assert amount == 1000 and "ниже порога" in why


def test_no_topup_when_enough_or_disabled():
    assert plan_topup(RULE, 800, 0, 50000)[0] == 0
    assert plan_topup({**RULE, "enabled": False}, 100, 0, 50000)[0] == 0
    assert plan_topup(RULE, None, 0, 50000)[0] == 0


def test_daily_cap_limits_portion():
    assert plan_topup({**RULE, "amount": 2000}, 100, 1500, 50000)[0] == 1500  # остаток лимита
    assert plan_topup(RULE, 100, 2500, 50000)[0] == 0  # меньше минимума WB — не пополняем
    assert plan_topup(RULE, 100, 3000, 50000)[0] == 0


def test_not_enough_money_on_source():
    amount, why = plan_topup(RULE, 100, 0, 700)
    assert amount == 0 and "нужно 1000" in why


def test_portion_at_least_wb_minimum():
    assert plan_topup({**RULE, "amount": 300}, 100, 0, 50000)[0] == 1000


def test_unknown_balance_does_not_topup():  # P0 #214 п. 4: баланс неизвестен — вслепую не пополняем
    amount, why = plan_topup(RULE, 100, 0, None)
    assert amount == 0 and "неизвестен" in why


def test_available_by_source():
    bal = {"balance": 11083, "net": 0, "bonus": 15187}
    assert (available(bal, 0), available(bal, 1), available(bal, 3)) == (11083, 0, 15187)


def test_check_rule():
    assert check_rule(RULE) is None
    assert "1000" in check_rule({**RULE, "amount": 500})
    assert check_rule({**RULE, "daily_cap": 500}) is not None
    assert check_rule({**RULE, "source": 2}) is not None
