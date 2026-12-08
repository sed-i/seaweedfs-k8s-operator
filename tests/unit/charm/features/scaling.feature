Feature: Scaling out: units join on their own, the master and the S3 endpoint are on pod 0
  Every unit runs a volume server, a filer and an S3 gateway, and reports to the one master, on
  pod 0. The related charms get the S3 endpoint of pod 0, whichever unit is the leader. A unit
  that leaves moves its volumes to the units that stay first. The defaults and the notation are
  those of requirements.feature.

  Scenario: The unit on pod 0 runs the master
    When the "seaweedfs-pebble-ready" hook runs
    Then the workload command has "-ip={pod 0}"
    And the workload command has "-master.volumeSizeLimitMB=1024"
    And the workload command does not have "-master=false"

  Scenario: A unit on another pod reports to the master on pod 0
    Given the application has 3 planned units
    And the unit is on pod 2
    When the "seaweedfs-pebble-ready" hook runs
    Then the workload command has "-ip={pod 2}"
    And the workload command has "-master=false"
    And the workload command has "-master.peers={pod 0}:9333"
    And the workload command does not have "-master.volumeSizeLimitMB=1024"

  Scenario: The leader on another pod creates the buckets on pod 0, and gives its endpoint
    Given the application has 3 planned units
    And the unit is on pod 2
    And a relation "mimir"
    When the "update-status" hook runs
    Then the bucket "s3-credentials-{mimir}" is created
    And the buckets are created at the S3 endpoint of pod 0
    And "mimir" is given the endpoint "http://{pod 0}:8333"
    And the unit status is active

  Scenario: A unit that leaves moves its volumes to the units that stay, then leaves the cluster
    Given the application has 2 planned units
    And the unit is on pod 3
    And the evacuation moves every volume off the unit
    When the "data-storage-detaching" hook runs
    Then the weed shell sessions are, in order:
      | lock\nvolumeServer.state -nodes {pod 3}:8080 -maintenanceOn\nvolumeServer.evacuate -node {pod 3}:8080 -target {pod 1}:8080 -skipNonMoveable -apply\nvolumeServer.evacuate -node {pod 3}:8080 -target {pod 0}:8080 -skipNonMoveable -apply\nunlock\n |
      | lock\nvolumeServer.state -nodes {pod 3}:8080 -maintenanceOn\nvolumeServer.leave -node {pod 3}:8080 -apply\nunlock\n |
    And the unit status is maintenance: Evacuating volumes to the units that stay

  Scenario: Volumes left behind are fine when a unit that stays has a copy of each
    Given the application has 2 planned units
    And the unit is on pod 3
    And the storage of the unit holds a volume
    And weed shell prints "      DataNode {pod 3}:8080 hdd(volume:1/10000)\n          volume Id:3, Size:8, ReplicaPlacement:001, Collection:config-bucket, Version:3\n      DataNode {pod 0}:8080 hdd(volume:1/10000)\n          volume Id:3, Size:8, ReplicaPlacement:001, Collection:config-bucket, Version:3\n"
    When the "data-storage-detaching" hook runs
    Then the weed shell sessions are, in order:
      | lock\nvolumeServer.state -nodes {pod 3}:8080 -maintenanceOn\nvolumeServer.evacuate -node {pod 3}:8080 -target {pod 1}:8080 -skipNonMoveable -apply\nvolumeServer.evacuate -node {pod 3}:8080 -target {pod 0}:8080 -skipNonMoveable -apply\nunlock\n |
      | volume.list\n |
      | lock\nvolumeServer.state -nodes {pod 3}:8080 -maintenanceOn\nvolumeServer.leave -node {pod 3}:8080 -apply\nunlock\n |

  Scenario: A volume no unit that stays has a copy of keeps the unit, in error
    Given the application has 2 planned units
    And the unit is on pod 3
    And the storage of the unit holds a volume
    And weed shell prints "      DataNode {pod 3}:8080 hdd(volume:1/10000)\n          volume Id:3, Size:8, ReplicaPlacement:001, Collection:config-bucket, Version:3\n      DataNode {pod 4}:8080 hdd(volume:1/10000)\n          volume Id:3, Size:8, ReplicaPlacement:001, Collection:config-bucket, Version:3\n"
    When the "data-storage-detaching" hook runs
    Then the hook fails with "Volume evacuation failed: no unit that stays has a copy of volume 3"
    And weed shell runs 2 sessions

  Scenario: A unit the cluster does not list keeps its volumes, in error
    Given the application has 2 planned units
    And the unit is on pod 3
    And the storage of the unit holds a volume
    When the "data-storage-detaching" hook runs
    Then the hook fails with "the volume server of this unit is not in the cluster"
    And weed shell runs 2 sessions

  Scenario: EC shards left behind keep the unit, in error, with a hint
    Given the application has 2 planned units
    And the unit is on pod 3
    And the storage of the unit holds an EC shard
    When the "data-storage-detaching" hook runs
    Then the hook fails with "Volume evacuation failed: EC shards remain on the unit"
    And an error matching "ec.balance -apply" is logged
    And weed shell runs 1 session

  Scenario: A unit without volumes only leaves the cluster
    Given the application has 2 planned units
    And the unit is on pod 2
    And the storage of the unit holds no volume
    When the "data-storage-detaching" hook runs
    Then the weed shell sessions are, in order:
      | lock\nvolumeServer.state -nodes {pod 2}:8080 -maintenanceOn\nvolumeServer.leave -node {pod 2}:8080 -apply\nunlock\n |

  Scenario: A unit without volumes is removed even if it cannot leave the cluster
    Given the application has 2 planned units
    And the unit is on pod 2
    And the storage of the unit holds no volume
    And weed shell exits with code 1
    When the "data-storage-detaching" hook runs
    Then a warning matching "Leaving the cluster failed: .*exit code 1" is logged

  Scenario: Nothing is moved when the application goes away
    Given the application has 0 planned units
    And the unit is on pod 3
    And the storage of the unit holds a volume
    And the storage of the unit cannot be listed
    When the "data-storage-detaching" hook runs
    Then nothing is run in the workload container

  Scenario: Detaching the storage of a unit that stays keeps its volume server
    Given the application has 2 planned units
    And the unit is on pod 1
    And the storage of the unit holds a volume
    And the storage of the unit cannot be listed
    When the "data-storage-detaching" hook runs
    Then the hook fails with "not one of the highest units"
    And nothing is run in the workload container

  Scenario Outline: A unit whose volumes cannot be moved stays, in error, for Juju to retry
    Given the application has 2 planned units
    And the unit is on pod 2
    And the storage of the unit holds a volume
    And <failure>
    When the "data-storage-detaching" hook runs
    Then the hook fails with "<reason>"
    And weed shell runs 1 session

    Examples:
      | failure | reason |
      | weed shell exits with code 1 | Volume evacuation failed: .*exit code 1 |
      | weed shell says "error: failed to move volume 3 from x" on stderr | Volume evacuation failed: error: failed to move volume 3 from x |

  Scenario: A unit without pebble stays, in error, for Juju to retry
    Given the application has 2 planned units
    And the unit is on pod 2
    And pebble is not reachable
    When the "data-storage-detaching" hook runs
    Then the hook fails with "Waiting for Pebble"
    And nothing is run in the workload container

  Scenario: A unit that leaves blocks the units that stay when the plan has fewer units than copies
    Given the units are peers
    And the copies config option is 2
    And the unit status is active
    When the "cluster-relation-departed" hook runs
    Then the S3 endpoint is probed, not waited for
    And the unit status is blocked: copies=2 needs 2 units, the application is planned for 1: writes may fail until the units join

  Scenario: A unit that joins clears a block on the copies the plan no longer asks for
    Given the application has 2 planned units
    And the units are peers
    And the copies config option is 2
    And the unit status is blocked: copies=2 needs 2 units, the application is planned for 1: writes may fail until the units join
    When the "cluster-relation-joined" hook runs
    Then the S3 endpoint is probed, not waited for
    And the unit status is active
