Feature: Each hook reconciles only what it may have changed
  The workload (config file, pebble layer, service) is restored only on the hooks after which it
  may be gone or out of date (the container restarted, a new leader, a new charm revision or a
  config change), so that what an admin does to it while troubleshooting stays until then. The
  buckets and the relation data are cheap and idempotent: they are reconciled on the hooks that
  may change them, and on update-status. The unit status is set at the end of every hook that
  learns something new. The defaults and the notation are those of requirements.feature.

  Scenario Outline: The bucket of the config option is created on the hooks unrelated to the relation
    Given the bucket config option is "config-bucket"
    When the "<hook>" hook runs
    Then the bucket "config-bucket" is created
    And the unit status is active

    Examples:
      | hook           |
      | update-status  |
      | config-changed |
      | leader-elected |
      | upgrade-charm  |

  Scenario Outline: The hooks that cannot change the buckets leave them alone
    Given the bucket config option is "config-bucket"
    When the "<hook>" hook runs
    Then no bucket is created
    And bucket creation is retried 0 times

    Examples:
      | hook    |
      | install |
      | start   |
      | stop    |

  Scenario Outline: The workload is configured on the hooks after which it may be gone or out of date
    Given the bucket config option is "config-bucket"
    When the "<hook>" hook runs
    Then the workload is configured
    And the workload version is "3.97"
    And the S3 endpoint is waited for

    Examples:
      | hook           |
      | leader-elected |
      | upgrade-charm  |
      | config-changed |

  Scenario Outline: The hooks that reconcile only the buckets leave the workload alone
    Given the bucket config option is "config-bucket"
    When the "<hook>" hook runs
    Then the workload is not configured
    And the workload version is ""
    And the bucket "config-bucket" is created
    And the S3 endpoint is probed, not waited for

    Examples:
      | hook           |
      | update-status  |

  Scenario: What an admin did to the workload survives update-status
    Given the bucket config option is "config-bucket"
    And the "seaweedfs-pebble-ready" hook has run
    And the admin has stopped the workload
    When the "update-status" hook runs
    Then the workload is stopped

  Scenario Outline: The buckets are created only once the workload answers, on the hooks that configure it
    Given the bucket config option is "config-bucket"
    When the "<hook>" hook runs
    Then the buckets are created once the S3 endpoint answers

    Examples:
      | hook                   |
      | seaweedfs-pebble-ready |
      | leader-elected         |

  Scenario: A second pebble-ready leaves the pebble layer as it was
    Given the bucket config option is "config-bucket"
    And the "seaweedfs-pebble-ready" hook has run
    When the "seaweedfs-pebble-ready" hook runs
    Then the pebble layers are unchanged

  Scenario: pebble-ready gives the relations their buckets
    Given a relation "mimir"
    When the "seaweedfs-pebble-ready" hook runs
    Then "mimir" is given the bucket "s3-credentials-{mimir}"

  Scenario Outline: A change of the pebble check reconciles the buckets
    Given the bucket config option is "config-bucket"
    And the workload has its "s3-online" pebble check
    When the "<hook>" hook runs
    Then the bucket "config-bucket" is created

    Examples:
      | hook                             |
      | seaweedfs-pebble-check-failed    |
      | seaweedfs-pebble-check-recovered |

  Scenario: A departing relation gets no bucket and no data
    Given the bucket config option is "config-bucket"
    And a relation "mimir"
    When the "s3-credentials-relation-broken" hook runs for "mimir"
    Then the bucket "config-bucket" is created
    And "mimir" is given nothing

  Scenario: A stale failure status is replaced on the next hook
    Given the bucket config option is "config-bucket"
    And the unit status is blocked: old problem
    When the "update-status" hook runs
    Then the unit status is active

  Scenario Outline: A hook that does not reconcile keeps the status as it was
    Given the bucket config option is "config-bucket"
    And the unit status is <status>
    When the "stop" hook runs
    Then no bucket is created
    And the unit status is <status>

    Examples:
      | status                                      |
      | waiting: S3 endpoint unreachable: refused   |
      | blocked: Cannot create bucket 'b': HTTP 403 |
      | active                                      |
