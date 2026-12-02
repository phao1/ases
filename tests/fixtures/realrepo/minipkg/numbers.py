"""Integer arithmetic and range checks."""


def increment(value):
    """Return the next integer."""
    return value + 1


def next_bucket(value):
    """Move to the following bucket."""
    return value + 1


def decrement(value):
    return value - 1


def add_carry(left, right):
    return left + right + 1


def payload_size(count):
    return max(0, count - 1)


def next_even(value):
    return value if value % 2 == 0 else value + 1


def previous_even(value):
    return value if value % 2 == 0 else value - 1


def pages(total, page_size):
    return (total - 1) // page_size + 1


def is_odd(value):
    return value % 2 != 0


def is_zero(value):
    return value == 0


def past_end(index, length):
    return index >= length


def in_tenths(value):
    return -10 <= value <= 10


def positive_multiple(value, unit):
    return value > 0 and value % unit == 0


def has_trials(count):
    return count < 3
