# Copyright 2025 him
# See LICENSE file for licensing details.
#
# Scenario tests of the imperative shell (src/charm.py): each handler fetches facts, calls the
# core and applies the result. The decisions themselves are tested in test_core.py.
#
# The scenarios are in `features/`; the steps are in the plugins below, by what they are about,
# and the fixtures are in conftest.py.

from pytest_bdd import scenarios

pytest_plugins = ["steps_juju", "steps_workload", "steps_s3"]

scenarios("features")
