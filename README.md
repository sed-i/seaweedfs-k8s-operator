# seaweedfs-k8s-operator
[![Charmhub Badge](https://charmhub.io/seaweedfs-k8s/badge.svg)](https://charmhub.io/seaweedfs-k8s)


## Purpose
This charm is intended to be used as a stand-in for s3-integrator + (micro)ceph for testing purposes.
When testing charms, instead of deploying (micro)ceph, s3-integrator, setting config options and
running the sync-credentials action, this charm mimics the s3 relation interface and provides an
s3 endpoint.

## Compared to s3-integrator
### Relation data
This charm does not use the s3 library. Instead, it renderes the relation data itself.
For a related charm, relation data may look like this:

```yaml
  - relation-id: 7
    endpoint: s3
    related-endpoint: s3-credentials
    application-data:
      access-key: placeholder
      bucket: s3-credentials-7
      endpoint: http://swfs-0.swfs-endpoints.welcome-k8s.svc.cluster.local:8333
      secret-key: placeholder
```

Note that the bucket name is automatically derived from the relation id. No config options needed.

### Bucket name
In the past there has been some confusion about who decides on the bucket name - the requesting charm
(e.g. mimir, loki, tempo), or the s3-integrator charm. It seems like everyone agrees now that it's the
s3-integrator where the bucket name should be set (via config option).

In this charm, the same principle holds, but the name of a relation's bucket is not configurable, because:
1. For testing purposes, we don't care that the bucket name is not fixed.
2. This way we could relate multiple charms to the same seaweedfs charm, unlike s3-integrator where each
   app (mimir, loki, tempo) have their own s3-integrator due to different bucket names.

The `bucket` config option (default: `default-bucket`) names an additional bucket, which the leader
unit creates if it does not exist. It does not affect the per-relation buckets. The name must be a
valid S3 bucket name (3-63 lowercase letters, digits, hyphens or dots, starting and ending with a
letter or digit); an invalid name puts the unit in blocked status.

## Usage example
Here's a sample bundle

```mermaid
graph LR
mc ---|s3:s3-credentials| swfs
mw ---|mimir-cluster| mc
tw ---|tempo-cluster| tc
tc ---|s3:s3-credentials| swfs
```

```yaml
bundle: kubernetes
applications:
  mc:
    charm: mimir-coordinator-k8s
    channel: 1/edge
    revision: 43
    base: ubuntu@22.04/stable
    resources:
      nginx-image: 14
      nginx-prometheus-exporter-image: 4
    scale: 1
    constraints: arch=amd64
  mw:
    charm: mimir-worker-k8s
    channel: 1/edge
    revision: 50
    base: ubuntu@22.04/stable
    resources:
      mimir-image: 16
    scale: 1
    options:
      role-all: true
    constraints: arch=amd64
    trust: true
  swfs:
    charm: seaweedfs-k8s
    channel: edge
    revision: 5
    base: ubuntu@24.04/stable
    scale: 1
    constraints: arch=amd64
  tc:
    charm: tempo-coordinator-k8s
    channel: 1/edge
    revision: 79
    base: ubuntu@22.04/stable
    resources:
      nginx-image: 7
      nginx-prometheus-exporter-image: 4
    scale: 1
    constraints: arch=amd64
    trust: true
  tw:
    charm: tempo-worker-k8s
    channel: 1/edge
    revision: 59
    base: ubuntu@22.04/stable
    resources:
      tempo-image: 6
    scale: 1
    options:
      role-all: true
    constraints: arch=amd64
    trust: true
relations:
- - mc:s3
  - swfs:s3-credentials
- - mw:mimir-cluster
  - mc:mimir-cluster
- - tw:tempo-cluster
  - tc:tempo-cluster
- - tc:s3
  - swfs:s3-credentials
```

## Manual testing
```bash
juju ssh --container seaweedfs swfs/0 /charm/bin/pebble logs -f | grep -iE "error|fail"

# Make sure size is growing
juju ssh --container seaweedfs swfs/0 du -hc /data
```

```bash
# Refs:
# https://github.com/seaweedfs/seaweedfs/blob/master/docker/compose/local-filer-backup-compose.yml
# https://github.com/seaweedfs/seaweedfs/blob/master/.github/workflows/s3tests.yml

UNIT=$(juju status --format=yaml | yq '.applications.swfs.units.swfs/0.address')

curl --fail -I http://$UNIT:9333/cluster/healthz

# Master server
curl -s http://$UNIT:9333/cluster/status

# Volume server
curl -s http://$UNIT:8080/status

# Filer
curl -s http://$UNIT:8888/

# S3 server
curl -s http://$UNIT:8333/
```

```bash
sudo apt install s3cmd

s3cmd --host=$UNIT:8333 --access_key=placeholder --secret_key=placeholder --host-bucket= --no-ssl ls
s3cmd --host=$UNIT:8333 --access_key=placeholder --secret_key=placeholder --host-bucket= --no-ssl mb s3://loki
```

### Inspecting buckets with the `shell` action
The `shell` action runs [`weed shell`](https://github.com/seaweedfs/seaweedfs/wiki/Weed-Shell)
commands in the workload container, against the master (port 9333) and the filer (port 8888) of
the charm, and returns what they print.

Per-relation buckets are named `s3-credentials-<relation id>` (see `juju status --relations`),
next to the bucket from the `bucket` config option. Each bucket is a directory under `/buckets`
in the filer.

```bash
juju run swfs/0 shell command="s3.bucket.list"      # buckets, with size and chunk count
juju run swfs/0 shell command="fs.tree /buckets"    # every bucket, with its contents
juju run swfs/0 shell command="fs.ls -l /buckets/s3-credentials-7"   # one bucket, long format
juju run swfs/0 shell command="fs.du /buckets"      # logical size of all buckets
juju run swfs/0 shell command="fs.cat /buckets/s3-credentials-7/path/to/object"
juju run swfs/0 shell command="help"                # all the commands
```

For example, with mimir related to swfs, `fs.tree /buckets` shows that mimir has written its
cluster seed file into the bucket of its relation:

```
$ juju run swfs/0 shell command="fs.tree /buckets"
...
output: |-
  buckets
  ├──default-bucket
  └──s3-credentials-7
      └──blocks
          └──__mimir_cluster
              └──mimir_cluster_seed.json
  5 directories, 1 files
```

Notes:
- The results are `output`, what the commands print, and `messages`, what `weed shell` says on
  stderr, if anything. That is where the errors are: `weed shell` exits successfully even for
  `command=bogus`, so the action does not fail, and `messages` says `unknown command: bogus`.
  Other commands say what they did there, e.g. `created bucket x` for `s3.bucket.create -name x`.
- Juju prints `output` as one quoted string if it contains tabs, as `s3.bucket.list` and `fs.du`
  do. For plain text:
  `juju run swfs/0 shell command="fs.du /buckets" --format json 2>/dev/null | jq -r '."swfs/0".results.output'`.
- Several commands, one per line, run in a single `weed shell` session. `juju run` reads
  `key=value` as YAML, in which a newline in a plain value turns into a space, so quote the value:
  `juju run swfs/0 shell command='"lock\ns3.bucket.list\nunlock"'`. A session is what makes `lock`
  hold for the commands after it.
- The action fails on a unit that is not the leader, when scaled out, when pebble is not
  reachable, and when `weed shell` fails or takes more than 60 seconds.
- The workload container is Alpine (BusyBox) and has no `curl`. The filer HTTP API is reachable
  from the host instead: `curl -H 'Accept: application/json' "http://$UNIT:8888/buckets/?pretty=y"`.
