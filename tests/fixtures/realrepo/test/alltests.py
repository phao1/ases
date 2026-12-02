"""Run the fixture's unittest suite from the checkout root."""

import sys
import unittest

import checks

if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromModule(checks)
    sys.exit(not unittest.TextTestRunner().run(suite).wasSuccessful())
