Feature: The copies option decides how many units hold each volume
  The master, on pod 0, gives every volume as many copies as the copies option says, each on
  another unit, and repairs the ones that were lost. The other units do not depend on it. More
  copies than units, or a number out of range, blocks the units, and never drops copies. The
  defaults and the notation are those of requirements.feature.

  Scenario: By default the master keeps one copy
    When the "seaweedfs-pebble-ready" hook runs
    Then the workload command has "-master.defaultReplication=000"
    And the environment variable "WEED_MASTER_MAINTENANCE_SCRIPTS" of the workload is "lock;volume.configure.replication -replication=000;volume.fix.replication -apply;unlock"

  Scenario: The master keeps as many copies as the admin asks for
    Given the application has 2 planned units
    And the copies config option is 2
    When the "seaweedfs-pebble-ready" hook runs
    Then the workload command has "-master.defaultReplication=001"
    And the environment variable "WEED_MASTER_MAINTENANCE_SCRIPTS" of the workload is "lock;volume.configure.replication -replication=001;volume.fix.replication -apply;unlock"
    And the unit status is active

  Scenario: A change of the copies reaches the master
    Given the application has 2 planned units
    And the "seaweedfs-pebble-ready" hook has run
    When the admin sets the copies config option to 2
    Then the workload command has "-master.defaultReplication=001"

  Scenario: The units on other pods do not depend on the copies
    Given the application has 3 planned units
    And the unit is on pod 2
    And the copies config option is 3
    When the "seaweedfs-pebble-ready" hook runs
    Then the workload command does not have "-master.defaultReplication=002"
    And the workload has no environment variable "WEED_MASTER_MAINTENANCE_SCRIPTS"

  Scenario: More copies than planned units blocks the unit, and the copies are still asked for
    Given the copies config option is 2
    When the "seaweedfs-pebble-ready" hook runs
    Then the workload command has "-master.defaultReplication=001"
    And the unit status is blocked: copies=2 needs 2 units, the application is planned for 1: writes may fail until the units join

  Scenario Outline: An invalid number of copies blocks the unit and leaves the master as it is
    Given the copies config option is <copies>
    When the "seaweedfs-pebble-ready" hook runs
    Then the workload is not configured
    And the unit status is blocked: Invalid copies <copies>: use 1, 2 or 3

    Examples:
      | copies |
      | 0      |
      | 4      |

  Scenario: An invalid number of copies leaves the other units running
    Given the copies config option is 0
    And the unit is not the leader
    And the unit is on pod 1
    When the "seaweedfs-pebble-ready" hook runs
    Then the workload is configured
    And the unit status is blocked: Invalid copies 0: use 1, 2 or 3

  Scenario: An invalid number of copies does not stop the buckets
    Given the copies config option is 0
    And the bucket config option is "config-bucket"
    When the "config-changed" hook runs
    Then the bucket "config-bucket" is created
