# seaweedfs-k8s-operator
[![Charmhub Badge](https://charmhub.io/seaweedfs-k8s/badge.svg)](https://charmhub.io/seaweedfs-k8s)


## Purpose
SeaweedFS-based S3 storage for home labs. Deploy it, relate it to any charm that needs an S3
bucket (mimir, loki, tempo, ...), and it creates the bucket and hands the endpoint and credentials
over the `s3` relation interface. There is no (micro)ceph to deploy, no s3-integrator to configure
and no `sync-credentials` action to run.

Things to know before relying on it:
- One unit only: with more than one planned unit, every unit is blocked.
- The credentials do not protect the data. The S3 endpoint (port 8333, plain HTTP) lets anyone who
  can reach it list, read, write and delete every bucket without credentials: the `anonymous`
  identity of its S3 config may do everything, and the charm itself creates the buckets that way.
  A request that carries credentials is checked, so a wrong key is refused while none is accepted.
  Every requirer gets the same pair, `placeholder`. Keep the unit on a network you trust.
- The data lives on the `data` storage of the unit, which is 1 GiB unless you ask for more when
  deploying: `juju deploy seaweedfs-k8s --storage data=<size>`.

What the charm does for an admin and for the related charms is written down as scenarios, which the unit tests run, in [tests/unit/charm/features/requirements.feature](tests/unit/charm/features/requirements.feature).

## Compared to s3-integrator
### Relation data
This charm writes the relation data with the `s3` charm library (`charms.data_platform_libs.v0.s3`),
but without waiting for the requirer to ask for a bucket, and without the library's event observers.
For a related charm, relation data may look like this:

```yaml
  - relation-id: 7
    endpoint: s3
    related-endpoint: s3-credentials
    application-data:
      access-key: placeholder
      bucket: relation-7
      endpoint: http://swfs-0.swfs-endpoints.welcome-k8s.svc.cluster.local:8333
      secret-key: placeholder
```

Here the requirer asked for the bucket `relation-7`, as mimir does, and that is the one it got.
If it asks for none, it gets `s3-credentials-<relation id>`. No config options needed.

### Bucket name
In the past there has been some confusion about who decides on the bucket name - the requesting charm
(e.g. mimir, loki, tempo), or the s3-integrator charm. It seems like everyone agrees now that it's the
s3-integrator where the bucket name should be set (via config option).

In this charm, the same principle holds: if the `bucket` config option is set, every relation gets
that bucket, whatever the requirer asks for. Unlike with s3-integrator, setting it is not needed,
because:
1. We don't care that the bucket name is not fixed: what the requirer asks for will do.
2. This way we could relate multiple charms to the same seaweedfs charm, unlike s3-integrator where each
   app (mimir, loki, tempo) have their own s3-integrator due to different bucket names.

The rules for choosing, creating and validating bucket names (what the leader unit creates, what an
invalid name does) are in the description of the `bucket` config option, in
[charmcraft.yaml](charmcraft.yaml) or with `juju config swfs`.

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
