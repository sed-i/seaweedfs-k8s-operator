Feature: Requirements: S3 buckets for the charms related to seaweedfs-k8s
  What an admin or a related charm can observe: the buckets, the relation data, the unit status,
  the actions and the workload. A scenario belongs here only if its outcome is observable that
  way; how the charm gets there (which hook does what, the reconcile action, retries, logging,
  riding out failures) belongs in the other feature files.

  Unless a scenario says otherwise: the unit is the leader of a single planned unit, on pod 0,
  pebble is reachable, the bucket config option is not set, there is no relation, the S3
  endpoint answers and accepts every bucket, and weed version prints version 3.97. In a bucket
  name or a status, {mimir} stands for the id of the relation named "mimir", and {bucket name
  rule} for the rule that the charm gives for a valid bucket name; {pod N} stands for the FQDN
  of the pod of ordinal N. In weed shell text, a backslash followed by n stands for a newline.
  A list of buckets that are created stands for exactly those bucket creation requests, in any
  order.

  Rule: Every relation gets a bucket

    Scenario: Each relation gets the bucket named after it
      Given a relation "loki"
      And a relation "tempo"
      When the "update-status" hook runs
      Then the buckets "s3-credentials-{loki}, s3-credentials-{tempo}" are created
      And "loki" is given the bucket "s3-credentials-{loki}"
      And "tempo" is given the bucket "s3-credentials-{tempo}"

    Scenario: A related charm is given the credentials and the S3 endpoint
      Given a relation "mimir"
      When the "update-status" hook runs
      Then "mimir" is given the bucket "s3-credentials-{mimir}"
      And "mimir" is given the access key "placeholder"
      And "mimir" is given the secret key "placeholder"
      And "mimir" is given a plain HTTP endpoint on port 8333

    Scenario: The relation data holds only the keys of the s3 interface
      Given a relation "mimir" that asks for the bucket "mimir-data"
      When the "s3-credentials-relation-changed" hook runs for "mimir"
      Then "mimir" is given only the keys "access-key, bucket, endpoint, secret-key"

    Scenario: A relation is given its bucket as soon as it is created
      Given a relation "mimir"
      When the "s3-credentials-relation-created" hook runs for "mimir"
      Then "mimir" is given the bucket "s3-credentials-{mimir}"

    Scenario: The bucket a requirer asks for is created in addition, and given
      Given a relation "mimir" that asks for the bucket "mimir-data"
      When the "update-status" hook runs
      Then the buckets "s3-credentials-{mimir}, mimir-data" are created
      And "mimir" is given the bucket "mimir-data"

    Scenario: A request is met as soon as the requirer makes it
      Given a relation "mimir" that asks for the bucket "mimir-data"
      When the "s3-credentials-relation-changed" hook runs for "mimir"
      Then the buckets "s3-credentials-{mimir}, mimir-data" are created
      And "mimir" is given the bucket "mimir-data"

    Scenario: A bucket that exists already is not an error
      Given the bucket config option is "config-bucket"
      And bucket creation gets HTTP 409
      When the "update-status" hook runs
      Then the unit status is active

  Rule: The bucket config option decides the bucket of every relation

    Scenario: The bucket of the config option is created
      Given the bucket config option is "my-bucket"
      When the "config-changed" hook runs
      Then the bucket "my-bucket" is created

    Scenario: The bucket of the config option is given over the one a requirer asks for
      Given the bucket config option is "config-bucket"
      And a relation "mimir" that asks for the bucket "mimir-data"
      When the "update-status" hook runs
      Then the buckets "config-bucket, s3-credentials-{mimir}, mimir-data" are created
      And "mimir" is given the bucket "config-bucket"

    Scenario: The bucket a relation is given follows the config option
      Given a relation "mimir" that asks for the bucket "mimir-data"
      When the "update-status" hook runs
      Then "mimir" is given the bucket "mimir-data"
      When the admin sets the bucket config option to "config-bucket"
      Then "mimir" is given the bucket "config-bucket"
      When the admin unsets the bucket config option
      Then "mimir" is given the bucket "mimir-data"

    Scenario: Without a config option nor a relation, there is no bucket to create
      When the "update-status" hook runs
      Then no bucket is created
      And the unit status is active

    Scenario: A bucket config option set to an empty string is as good as not set
      Given the bucket config option is ""
      When the "update-status" hook runs
      Then no bucket is created
      And the unit status is active

  Rule: The bucket config option decides what is in effect, and whether an invalid name blocks

    Scenario: An invalid bucket config option is reported, not used
      Given the bucket config option is "my bucket"
      And a relation "mimir"
      When the "update-status" hook runs
      Then the bucket "s3-credentials-{mimir}" is created
      And "mimir" is given the bucket "s3-credentials-{mimir}"
      And the unit status is blocked: Invalid bucket name 'my bucket': {bucket name rule}

    Scenario: An invalid bucket a requirer asks for blocks when no config option is set
      Given a relation "mimir" that asks for the bucket "My Bucket"
      When the "update-status" hook runs
      Then the bucket "s3-credentials-{mimir}" is created
      And "mimir" is given the bucket "s3-credentials-{mimir}"
      And the unit status is blocked: Invalid bucket name 'My Bucket': {bucket name rule}

    Scenario: An invalid bucket a requirer asks for is ignored when the config option is set
      Given the bucket config option is "config-bucket"
      And a relation "mimir" that asks for the bucket "My Bucket"
      When the "update-status" hook runs
      Then the buckets "config-bucket, s3-credentials-{mimir}" are created
      And "mimir" is given the bucket "config-bucket"
      And a warning matching "Ignoring invalid bucket name 'My Bucket' from relation .*the bucket config option is set" is logged
      And the unit status is active

    Scenario: A new config bucket that cannot be created leaves the previous bucket in effect
      Given the bucket config option is "new-bucket"
      And a relation "mimir"
      And the relation "mimir" was given the bucket "old-bucket"
      And creating the bucket "new-bucket" gets HTTP 403
      When the "config-changed" hook runs
      Then "mimir" is given the bucket "old-bucket"
      And the unit status is blocked: Cannot create bucket 'new-bucket': HTTP 403; the config bucket 'new-bucket' is not in effect; the relations still use their previous buckets

  Rule: Every unit serves S3; the leader owns the buckets

    Scenario Outline: A unit that is not the leader serves S3 and leaves the buckets to the leader
      Given the unit is not the leader
      And the bucket config option is "config-bucket"
      And a relation "mimir"
      When the "<hook>" hook runs
      Then no bucket is created
      And "mimir" is given nothing
      And the unit status is active

      Examples:
        | hook           |
        | update-status  |
        | config-changed |

    Scenario: A unit that is not the leader runs the workload once pebble is ready
      Given the unit is not the leader
      And the unit is on pod 1
      And the bucket config option is "config-bucket"
      When the "seaweedfs-pebble-ready" hook runs
      Then the workload is configured
      And the workload is running
      And the workload version is "3.97"
      And the S3 endpoint is waited for
      And no bucket is created
      And the unit status is active

    Scenario: A unit that is not the leader waits for its S3 endpoint
      Given the unit is not the leader
      And the S3 endpoint does not come up: "refused"
      When the "update-status" hook runs
      Then the unit status is waiting: S3 endpoint unreachable: refused

    Scenario: A unit that is not the leader waits when its S3 endpoint does not serve
      Given the unit is not the leader
      And the S3 endpoint answers HTTP 500
      When the "update-status" hook runs
      Then the unit status is waiting: S3 endpoint not serving: HTTP 500

    Scenario: A unit with nothing to create waits when its S3 endpoint does not serve
      Given the S3 endpoint answers HTTP 500
      When the "update-status" hook runs
      Then no bucket is created
      And the unit status is waiting: S3 endpoint not serving: HTTP 500

  Rule: The workload serves S3, with the proxy settings of the model

    Scenario: The workload is configured and started once pebble is ready
      Given the bucket config option is "config-bucket"
      When the "seaweedfs-pebble-ready" hook runs
      Then the workload is configured
      And the workload is running
      And the workload version is "3.97"
      And the unit status is active

    Scenario: The workload gets the proxy settings of the model
      Given the bucket config option is "config-bucket"
      And the model config "juju-https-proxy" is "https://proxy:1"
      And the model config "juju-no-proxy" is "a,b"
      When the "seaweedfs-pebble-ready" hook runs
      Then the environment variable "https_proxy" of the workload is "https://proxy:1"
      And the environment variable "no_proxy" of the workload is "a,b,.{cluster domain}"
      And the environment variable "http_proxy" of the workload is ""

  Rule: The unit status says what stands in the way

    Scenario: The unit waits for pebble
      Given pebble is not reachable
      And the bucket config option is "config-bucket"
      When the "update-status" hook runs
      Then no bucket is created
      And the unit status is waiting: Waiting for Pebble

    Scenario: A workload that fails to start blocks the unit, with the reason
      Given the workload fails to start
      And the bucket config option is "config-bucket"
      And a relation "mimir"
      When the "seaweedfs-pebble-ready" hook runs
      Then the unit status is blocked: Workload failed to start: replan failed: - exited quickly (run reconcile to retry)
      And no bucket is created
      And the S3 endpoint is not waited for

  Rule: The shell action runs weed shell commands against the workload

    Scenario: The shell action types the commands into weed shell and returns what it printed
      Given weed shell prints "master: localhost:9333 filer: localhost:8888\n> buckets\n└──default-bucket\n> block:   1 logical size: 92 /buckets\n> "
      When the admin runs the "shell" action with the command "fs.tree /buckets\n\nfs.du /buckets"
      Then the action returns the output "buckets\n└──default-bucket\nblock:   1 logical size: 92 /buckets" and no messages
      And weed shell is run against the charm's master and filer
      And weed shell is typed "fs.tree /buckets\nfs.du /buckets\n"

    Scenario: The shell action returns the messages apart from the output
      Given weed shell prints "master: localhost:9333 filer: localhost:8888\n> > "
      And weed shell says "I1130 08:16:12.522555 masterclient.go:230 redirected\n.unknown command: bogus\n" on stderr
      When the admin runs the "shell" action with the command "bogus"
      Then the action returns no output and the messages "unknown command: bogus"

    Scenario: The shell action needs pebble
      Given pebble is not reachable
      When the admin runs the "shell" action with the command "fs.ls /buckets"
      Then the action fails with "Waiting for Pebble"
      And nothing is run in the workload container

    Scenario: Any unit runs the shell action against the master on pod 0
      Given the unit is not the leader
      And the unit is on pod 2
      When the admin runs the "shell" action with the command "fs.ls /buckets"
      Then weed shell is run against the charm's master and filer

    Scenario: The shell action fails without a command
      When the admin runs the "shell" action with the command "  \n"
      Then the action fails with "No command given"
      And nothing is run in the workload container

    Scenario: The shell action fails when weed shell exits with an error
      Given weed shell exits with code 1
      And weed shell says "boom" on stderr
      When the admin runs the "shell" action with the command "fs.ls /buckets"
      Then the action fails with "weed shell failed: .*exit code 1"

    Scenario: The shell action fails when pebble cannot run weed shell
      Given pebble fails to run commands with an API error
      When the admin runs the "shell" action with the command "fs.ls /buckets"
      Then the action fails with "weed shell failed: .*boom"

    Scenario: The shell action times out and logs how to run it by hand
      Given pebble fails to run commands with a timeout
      When the admin runs the "shell" action with the command "fs.tree /buckets"
      Then the action fails with "weed shell failed: .*took too long"
      And a warning matching "timed out after 60" is logged
      And a warning matching "juju run .* shell command=" is logged
