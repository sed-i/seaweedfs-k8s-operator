Feature: The reconcile action recreates the world
  The admin runs the reconcile action to rebuild everything the charm owns from scratch,
  whatever hook ran last: the workload config, the pebble layer, the buckets and the relation
  data. The defaults and the notation are those of requirements.feature.

  Scenario: The reconcile action rebuilds the workload and the buckets
    Given the bucket config option is "config-bucket"
    And a relation "mimir"
    When the admin runs the "reconcile" action
    Then the workload is configured
    And the workload version is "3.97"
    And "mimir" is given the bucket "config-bucket"
    And the unit status is active

  Scenario: The reconcile action reports the buckets it left in place
    Given the bucket config option is "config-bucket"
    And a relation "mimir" that asks for the bucket "mimir-data"
    When the admin runs the "reconcile" action
    Then the action reports the buckets "config-bucket, s3-credentials-{mimir}, mimir-data"

  Scenario: The reconcile action creates the buckets only once the restarted workload answers
    Given the bucket config option is "config-bucket"
    When the admin runs the "reconcile" action
    Then the buckets are created once the S3 endpoint answers

  Scenario: The reconcile action clears a workload that failed to start
    Given the bucket config option is "config-bucket"
    And the "seaweedfs-pebble-ready" hook has run while the workload failed to start
    When the admin runs the "reconcile" action
    Then the action reports the buckets "config-bucket"
    And the unit status is active

  Scenario: The reconcile action restores what an admin did to the workload
    Given the bucket config option is "config-bucket"
    And the "seaweedfs-pebble-ready" hook has run
    And the admin has stopped the workload
    When the admin runs the "reconcile" action
    Then the workload is running

  Scenario: A changed proxy reaches the workload with the reconcile action
    Given the bucket config option is "config-bucket"
    And the "seaweedfs-pebble-ready" hook has run
    And the model config "juju-https-proxy" is "https://proxy:1"
    When the admin runs the "reconcile" action
    Then the environment variable "https_proxy" of the workload is "https://proxy:1"

  Scenario: The reconcile action fails with the reason, and shows it in the status
    Given the bucket config option is "config-bucket"
    And the unit status is active
    And bucket creation gets no reply: "refused"
    When the admin runs the "reconcile" action
    Then the action fails with "S3 endpoint unreachable: refused"
    And the unit status is waiting: S3 endpoint unreachable: refused

  Scenario: The reconcile action fails without pebble
    Given pebble is not reachable
    And the bucket config option is "config-bucket"
    When the admin runs the "reconcile" action
    Then the action fails with "Waiting for Pebble"

  Scenario: The reconcile action fails when the workload fails to start
    Given the workload fails to start
    And the bucket config option is "config-bucket"
    When the admin runs the "reconcile" action
    Then the action fails with "Workload failed to start"
    And no bucket is created

  Scenario: The reconcile action fails without trying when the S3 endpoint never came up
    Given the S3 endpoint does not come up: "refused"
    And the bucket config option is "config-bucket"
    When the admin runs the "reconcile" action
    Then the action fails with "S3 endpoint unreachable: refused"
    And no bucket is created

  Scenario: A unit that is not the leader reconciles its workload, not the buckets
    Given the unit is not the leader
    And the bucket config option is "config-bucket"
    When the admin runs the "reconcile" action
    Then the workload is configured
    And no bucket is created
    And the action returns no results
