Feature: The charm rides out the failures of the S3 endpoint and of the workload
  A failure that may heal leaves the unit waiting, not in error; a failure to read the workload
  version stops nothing. The defaults and the notation are those of requirements.feature.

  Scenario: pebble-ready waits instead of erroring when the endpoint is unreachable
    Given the bucket config option is "config-bucket"
    And bucket creation gets no reply: "refused"
    When the "seaweedfs-pebble-ready" hook runs
    Then the unit status is waiting: S3 endpoint unreachable: refused

  Scenario: No bucket is attempted when the S3 endpoint never came up
    Given the bucket config option is "config-bucket"
    And a relation "loki"
    And a relation "tempo"
    And the S3 endpoint does not come up: "refused"
    When the "update-status" hook runs
    Then no bucket is created
    And bucket creation is retried 0 times
    And the unit status is waiting: S3 endpoint unreachable: refused

  Scenario: No bucket is given when the S3 endpoint never came up
    Given the bucket config option is "config-bucket"
    And a relation "mimir"
    And the S3 endpoint does not come up: "refused"
    When the "update-status" hook runs
    Then "mimir" is given no bucket

  Scenario: An invalid bucket name is still reported when the S3 endpoint never came up
    Given the bucket config option is "not valid!"
    And the S3 endpoint does not come up: "refused"
    When the "update-status" hook runs
    Then the unit status is blocked: Invalid bucket name 'not valid!': {bucket name rule}

  Scenario Outline: Failing to read the workload version stops nothing
    Given the bucket config option is "config-bucket"
    And pebble fails to run commands with <error>
    When the "seaweedfs-pebble-ready" hook runs
    Then the workload version is ""
    And the workload is configured
    And the bucket "config-bucket" is created
    And the unit status is active

    Examples:
      | error             |
      | an API error      |
      | a change error    |
      | a timeout         |
      | a lost connection |

  Scenario: The workload version is empty when weed version exits with an error
    Given weed version exits with code 1
    When the "seaweedfs-pebble-ready" hook runs
    Then the workload version is ""
    And the workload is configured
    And the unit status is active

  Scenario: A workload that fails to start has no version
    Given the bucket config option is "config-bucket"
    And the workload fails to start
    When the "seaweedfs-pebble-ready" hook runs
    Then the workload version is ""

  Scenario: A workload that failed to start keeps blocking the unit until a reconcile succeeds
    Given the bucket config option is "config-bucket"
    And the "seaweedfs-pebble-ready" hook has run while the workload failed to start
    When the "update-status" hook runs
    Then the unit status is blocked: Workload failed to start: replan failed: - exited quickly (run reconcile to retry)

  Scenario: A stored workload failure reappears when the copies block clears
    Given the copies config option is 2
    And the "config-changed" hook has run while the workload failed to start
    When the "update-status" hook runs
    Then the unit status is blocked: copies=2 needs 2 units, the application is planned for 1: writes may fail until the units join
    Given the application has 2 planned units
    And the units are peers
    When the "cluster-relation-joined" hook runs
    Then the unit status is blocked: Workload failed to start: replan failed: - exited quickly (run reconcile to retry)

  Scenario: A workload that starts again is active
    Given the bucket config option is "config-bucket"
    And the "seaweedfs-pebble-ready" hook has run while the workload failed to start
    When the "seaweedfs-pebble-ready" hook runs
    Then the unit status is active

  Scenario: The upgrade-charm hook rechecks a workload that failed to start
    Given the bucket config option is "config-bucket"
    And the "seaweedfs-pebble-ready" hook has run while the workload failed to start
    When the "upgrade-charm" hook runs
    Then the workload is configured
    And the unit status is active
