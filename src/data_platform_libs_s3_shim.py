"""A shim for the `s3` charm library's provider, without its observer.

It keeps the library's relation-data writer and skips the `relation_changed` observer. The
charm reconciles the relation data itself, on every event that may change it (see
`SeaweedFSK8S.dispatcher` in `charm.py`). The lib's observer would only write a `data`
bookkeeping key into our databag and emit `credentials_requested`, which nothing observes;
this charm intentionally avoids avoidable observers, towards ops-free charm libraries.

`S3Publisher` bypasses `S3Provider.__init__` and relies on `update_connection_info` using
only `local_unit` (the leadership check), `charm.model` and `local_app` (the relation lookup
and write) and `relation_name`. Re-check this when fetching a newer lib; the relation data
contract test catches a change in the keys written.
"""

import ops
from charms.data_platform_libs.v0.s3 import S3Provider


class S3Publisher(S3Provider):
    """The s3 lib's provider, for its databag writer only.

    The lib's `__init__` would register an observer; this one does not.
    """

    def __init__(self, charm: ops.CharmBase, relation_name: str):
        # Skip `S3Provider.__init__`, which registers the observer: initialize the `ops.Object`,
        # then set the state `update_connection_info` reads, as the lib does.
        super(S3Provider, self).__init__(charm, relation_name)
        self.charm = charm
        self.local_app = charm.model.app
        self.local_unit = charm.unit
        self.relation_name = relation_name
