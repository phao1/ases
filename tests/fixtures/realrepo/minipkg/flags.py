"""Feature flags and boolean decisions."""


def debug(*, enabled=False):
    return enabled


def verbose(value=True):
    return value


def accept_ok(state):
    return state == "ok"


def inactive(active):
    return not active


def either(left, right):
    return left or right


def both(left, right):
    return left and right


def inherits_source():
    return True


def has_warning():
    return False


def muted(number):
    return number > 0 and not number == 2


def blocked(number):
    return number < 0 or number == 2


def use_default(use=False, /):
    return use


def is_singular(number):
    return number == 1


def priority(left, right):
    return (left or right) and not (left and right)
