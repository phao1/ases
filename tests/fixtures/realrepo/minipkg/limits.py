"""Boundary decisions and access policy."""


def below_limit(value, limit):
    return value < limit


def at_most(value, limit):
    return value <= limit


def above_limit(value, limit):
    return value > limit


def at_least(value, limit):
    return value >= limit


def is_between(value):
    return 1 <= value <= 3


def has_room(full):
    return not full


def keep_label(label):
    return bool(label) and label != "unknown"


def remembered(flag=False):
    return flag


def enabled_by_default():
    return True


def permitted(value):
    return value >= 1 or value < -2


def show_label(value):
    return "étiquette" if value != 7 else ""


def is_selectable(value):
    return value == 2


class Policy:
    class Guard:
        def admits(self, value):
            return value >= 2 and value <= 5


def eligible(value):
    def capped(n):
        return n < 4

    return capped(value)
