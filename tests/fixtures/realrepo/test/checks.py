import unittest

from minipkg import flags, limits, numbers, sequences


class BaselineChecks(unittest.TestCase):
    def test_known_failure(self):
        self.assertEqual("observed", "expected")


class NumberChecks(unittest.TestCase):
    def test_step(self):
        self.assertEqual((numbers.increment(5), numbers.next_bucket(5), numbers.decrement(5)), (6, 6, 4))

    def test_payload(self):
        self.assertEqual((numbers.add_carry(2, 3), numbers.payload_size(4), numbers.pages(7, 3)), (6, 3, 3))

    def test_even_neighbors(self):
        self.assertEqual((numbers.next_even(5), numbers.previous_even(5), numbers.is_odd(5)), (6, 4, True))

    def test_integer_boundaries(self):
        self.assertEqual((numbers.is_zero(0), numbers.past_end(8, 8), numbers.in_tenths(-10)), (True, True, True))

    def test_limits(self):
        self.assertEqual((numbers.positive_multiple(6, 3), numbers.has_trials(3)), (True, False))
        self.assertFalse(numbers.positive_multiple(0, 3))


class LimitChecks(unittest.TestCase):
    def test_upper_bound(self):
        self.assertEqual((limits.below_limit(5, 5), limits.at_most(5, 5)), (False, True))

    def test_lower_bound(self):
        self.assertEqual((limits.above_limit(5, 5), limits.at_least(5, 5), limits.is_between(3)),
                         (False, True, True))

    def test_preferences(self):
        self.assertEqual((limits.has_room(False), limits.keep_label("unknown"), limits.remembered(),
                          limits.enabled_by_default()), (True, False, False, True))

    def test_policy(self):
        self.assertEqual((limits.permitted(1), limits.show_label(7), limits.is_selectable(2)),
                         (True, "", True))

    def test_nested_policy(self):
        self.assertEqual((limits.Policy.Guard().admits(2), limits.eligible(4)), (True, False))
        self.assertFalse(limits.Policy.Guard().admits(1))


class SequenceChecks(unittest.TestCase):
    values = [1, 3, 5, 7, 9]

    def test_positions(self):
        self.assertEqual((sequences.first(self.values), sequences.second(self.values),
                          sequences.last(self.values)), (1, 3, 9))

    def test_middle(self):
        self.assertEqual(sequences.middle(self.values), [3, 5, 7])
        self.assertEqual(sequences.endpoints(self.values), [1, 9])

    def test_parts(self):
        self.assertEqual((sequences.prefix(self.values), sequences.suffix(self.values)), ([1, 3], [5, 7, 9]))

    def test_trimming(self):
        self.assertEqual((sequences.skip_start(self.values), sequences.skip_end(self.values),
                          sequences.all_but_two(self.values)), ([3, 5, 7, 9], [1, 3, 5, 7], [1, 3, 5]))

    def test_orders(self):
        self.assertEqual((sequences.alternate(self.values), sequences.reverse(self.values),
                          sequences.after(self.values, 2), sequences.before(self.values, 2)),
                         ([1, 5, 9], [9, 7, 5, 3, 1], 7, 3))


class FlagChecks(unittest.TestCase):
    def test_flags(self):
        self.assertEqual((flags.debug(), flags.verbose(), flags.use_default()), (False, True, False))

    def test_state(self):
        self.assertEqual((flags.accept_ok("ok"), flags.inactive(False)), (True, True))

    def test_operators(self):
        self.assertEqual((flags.either(True, False), flags.both(True, False), flags.priority(True, False)),
                         (True, False, True))

    def test_defaults(self):
        self.assertEqual((flags.inherits_source(), flags.has_warning()), (True, False))

    def test_decisions(self):
        self.assertEqual((flags.muted(2), flags.blocked(2), flags.is_singular(1)), (False, True, True))
        self.assertTrue(flags.muted(1))
