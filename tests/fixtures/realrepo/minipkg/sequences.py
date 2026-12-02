"""Accessors for common sequence positions and slices."""


def first(values):
    return values[0]


def middle(values):
    return values[1:-1]


def last(values):
    return values[-1]


def prefix(values):
    return values[:2]


def suffix(values):
    return values[2:]


def skip_start(values):
    return values[1:]


def skip_end(values):
    return values[:-1]


def alternate(values):
    return values[::2]


def reverse(values):
    return values[::-1]


def second(values):
    return values[1]


def endpoints(values):
    return values[:1] + values[-1:]


def after(values, index):
    return values[index + 1]


def before(values, index):
    return values[index - 1]


def all_but_two(values):
    return values[:-2]
