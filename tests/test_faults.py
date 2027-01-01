import pytest

from agentjudge.faults import FaultInjector


def draws(injector, count=1000):
    return [injector.should_fail("t001", key, 0) for key in range(count)]


def test_rate_zero_and_one():
    assert not any(draws(FaultInjector(0)))
    assert all(draws(FaultInjector(1)))


def test_same_args_same_answer():
    assert draws(FaultInjector(0.5, 3)) == draws(FaultInjector(0.5, 3))
    assert draws(FaultInjector(0.5, 3)) != draws(FaultInjector(0.5, 4))


def test_rate_is_roughly_right():
    assert 0.33 < sum(draws(FaultInjector(0.4))) / 1000 < 0.47


@pytest.mark.parametrize("rate", [-0.1, 1.1])
def test_invalid_rate(rate):
    with pytest.raises(ValueError):
        FaultInjector(rate)
