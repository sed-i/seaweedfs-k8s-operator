Feature: Bucket creation is retried while it may heal
  A bucket whose creation gets no reply, or a server error, is retried 3 times, with a pause
  before each retry; a refusal is not retried. What still fails is logged once per hook. The
  defaults and the notation are those of requirements.feature.

  Scenario: An unreachable endpoint is retried three times, then waited for
    Given the bucket config option is "config-bucket"
    And bucket creation gets no reply: "refused"
    When the "update-status" hook runs
    Then bucket creation is attempted 4 times
    And bucket creation is retried 3 times
    And the unit status is waiting: S3 endpoint unreachable: refused

  Scenario: The unit is in maintenance while bucket creation is retried
    Given the bucket config option is "config-bucket"
    And bucket creation gets no reply: "refused"
    When the "update-status" hook runs
    Then while retrying, the unit status went through:
      | maintenance: Retrying bucket creation (1/3) |
      | maintenance: Retrying bucket creation (2/3) |
      | maintenance: Retrying bucket creation (3/3) |

  Scenario: Retrying stops as soon as the endpoint answers
    Given the bucket config option is "config-bucket"
    And bucket creation gets no reply: "refused" once
    When the "update-status" hook runs
    Then bucket creation is attempted 2 times
    And bucket creation is retried 1 time
    And the unit status is active

  Scenario: Only the buckets that failed are retried and reported
    Given a relation "ok"
    And a relation "broken"
    And creating the bucket "s3-credentials-{broken}" gets no reply: "timed out"
    When the "update-status" hook runs
    Then the bucket "s3-credentials-{ok}" is created 1 time
    And the bucket "s3-credentials-{broken}" is created 4 times
    And bucket creation is attempted 5 times
    And "ok" is given the bucket "s3-credentials-{ok}"
    And "broken" is given nothing
    And the unit status is waiting: S3 endpoint unreachable: timed out

  Scenario: A bucket that heals on retry is given
    Given a relation "mimir"
    And bucket creation gets no reply: "refused" once
    When the "update-status" hook runs
    Then the bucket "s3-credentials-{mimir}" is created 2 times
    And "mimir" is given the bucket "s3-credentials-{mimir}"
    And the unit status is active

  Scenario: A server error is retried, then waited for
    Given the bucket config option is "config-bucket"
    And bucket creation gets HTTP 503
    When the "update-status" hook runs
    Then bucket creation is attempted 4 times
    And the unit status is waiting: Cannot create bucket 'config-bucket': HTTP 503

  Scenario: A refusal is not retried, and needs an admin
    Given the bucket config option is "config-bucket"
    And bucket creation gets HTTP 403
    When the "update-status" hook runs
    Then bucket creation is attempted 1 time
    And bucket creation is retried 0 times
    And the unit status is blocked: Cannot create bucket 'config-bucket': HTTP 403

  Scenario: The bucket failures are logged once per hook
    Given the bucket config option is "config-bucket"
    And a relation "loki"
    And a relation "tempo"
    And bucket creation gets no reply: "refused"
    When the "update-status" hook runs
    Then the bucket failures are logged once, as "Bucket failures: S3 endpoint unreachable: refused"

  Scenario: Nothing is logged when the buckets are fine
    Given the bucket config option is "config-bucket"
    When the "update-status" hook runs
    Then no warning is logged
