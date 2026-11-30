# seaweedfs-k8s-operator
[![Charmhub Badge](https://charmhub.io/seaweedfs-k8s/badge.svg)](https://charmhub.io/seaweedfs-k8s)


## Purpose
This charm is intended to be used as a stand-in for s3-integrator + (micro)ceph for testing purposes.
When testing charms, instead of deploying (micro)ceph, s3-integrator, setting config options and
running the sync-credentials action, this charm mimics the s3 relation interface and provides an
s3 endpoint.

## Compared to s3-integrator
### Relation data
This charm writes the relation data with the `s3` charm library (`charms.data_platform_libs.v0.s3`),
but without waiting for the requirer to ask for a bucket.
For a related charm, relation data may look like this:

```yaml
  - relation-id: 7
    endpoint: s3
    related-endpoint: s3-credentials
    application-data:
      access-key: placeholder
      bucket: relation-7
      data: '{"bucket": "relation-7"}'
      endpoint: http://swfs-0.swfs-endpoints.welcome-k8s.svc.cluster.local:8333
      secret-key: placeholder
```

The `data` key is kept by the library: the requirer's last request, as JSON. Here the requirer
asked for the bucket `relation-7`, as mimir does, and that is the one it got. If it asks for
none, it gets `s3-credentials-<relation id>`. No config options needed.

### Bucket name
In the past there has been some confusion about who decides on the bucket name - the requesting charm
(e.g. mimir, loki, tempo), or the s3-integrator charm. It seems like everyone agrees now that it's the
s3-integrator where the bucket name should be set (via config option).

In this charm, the same principle holds: if the `bucket` config option is set, every relation gets
that bucket, whatever the requirer asks for. Unlike with s3-integrator, setting it is not needed,
because:
1. For testing purposes, we don't care that the bucket name is not fixed.
2. This way we could relate multiple charms to the same seaweedfs charm, unlike s3-integrator where each
   app (mimir, loki, tempo) have their own s3-integrator due to different bucket names.

The leader unit creates the buckets that do not exist yet: the one of the config option, if set; the
one that each requirer asks for; and, in addition, `s3-credentials-<relation id>` for each relation,
which is a name to count on. The config option is not set by default.

A bucket name must be a valid S3 bucket name (3-63 lowercase letters, digits, hyphens or dots,
starting and ending with a letter or digit). An invalid name, from the config option or from a
requirer, puts the unit in blocked status. The relation then gets the next valid bucket in the
order above: the one it asked for, or the one named after it.

## Usage example
A sample bundle, which relates mimir to swfs, is in
[tests/integration/bundle.yaml](tests/integration/bundle.yaml). The integration tests deploy it,
with the charm packed from this repo in place of swfs from Charmhub.

```mermaid
graph LR
mc ---|s3:s3-credentials| swfs
mw ---|mimir-cluster| mc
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

Besides the bucket that each relation gets (see above), `s3-credentials-<relation id>` is created for
each relation (see `juju status --relations` for the ids). Each bucket is a directory under
`/buckets` in the filer.

```bash
juju run swfs/0 shell command="s3.bucket.list"      # buckets, with size and chunk count
juju run swfs/0 shell command="fs.tree /buckets"    # every bucket, with its contents
juju run swfs/0 shell command="fs.ls -l /buckets/relation-7"   # one bucket, long format
juju run swfs/0 shell command="fs.du /buckets"      # logical size of all buckets
juju run swfs/0 shell command="fs.cat /buckets/relation-7/path/to/object"
juju run swfs/0 shell command="help"                # all the commands
```

For example, with mimir related to swfs, `fs.tree` shows that mimir has written its cluster seed
file into the bucket it asked for:

```
$ juju run swfs/0 shell command="fs.tree /buckets/relation-7"
...
output: |-
  relation-7
  └──blocks
      └──__mimir_cluster
          └──mimir_cluster_seed.json
  3 directories, 1 files
```

Notes:
- The results are `output`, what the commands print, and `messages`, what `weed shell` says on
  stderr, if anything. That is where the errors are: `weed shell` exits successfully even for
  `command=bogus`, so the action does not fail, and `messages` says `unknown command: bogus`.
  Other commands say what they did there, e.g. `created bucket x` for `s3.bucket.create -name x`.
- Tabs are expanded to spaces and trailing spaces are dropped from what `weed shell` prints, so
  that `juju run` shows the output as lines. Without that, `juju run` prints a string with tabs
  or trailing spaces as one quoted line, with literal `\n` for the newlines. As a result,
  `fs.cat` does not show a file byte for byte.
- Several commands, one per line, run in a single `weed shell` session. `juju run` reads
  `key=value` as YAML, in which a newline in a plain value turns into a space, so quote the value:
  `juju run swfs/0 shell command='"lock\ns3.bucket.list\nunlock"'`. A session is what makes `lock`
  hold for the commands after it.
- The action fails on a unit that is not the leader, when scaled out, when pebble is not
  reachable, and when `weed shell` fails or takes more than 60 seconds.
- The workload container is Alpine (BusyBox) and has no `curl`. The filer HTTP API is reachable
  from the host instead: `curl -H 'Accept: application/json' "http://$UNIT:8888/buckets/?pretty=y"`.
