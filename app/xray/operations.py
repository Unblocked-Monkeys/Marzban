from functools import lru_cache
from pathlib import Path
from threading import Lock, RLock, Thread
from typing import TYPE_CHECKING

from sqlalchemy.exc import SQLAlchemyError

from app import logger, xray
from app.db import GetDB, crud
from app.models.node import NodeStatus
from app.models.user import UserResponse
from app.utils.concurrency import threaded_function
from app.xray.config import XRayConfig
from app.xray.node import NodeAPIError, ReSTXRayNode, XRayNode
from config import XRAY_GEO_NODE_CONFIG_DIR
from xray_api import XRay as XRayAPI
from xray_api.types.account import Account, XTLSFlows

if TYPE_CHECKING:
    from app.db import User as DBUser
    from app.db.models import Node as DBNode


@lru_cache(maxsize=None)
def get_tls():
    from app.db import GetDB, get_tls_certificate
    with GetDB() as db:
        tls = get_tls_certificate(db)
        return {
            "key": tls.key,
            "certificate": tls.certificate
        }


@threaded_function
def _add_user_to_inbound(api: XRayAPI, inbound_tag: str, account: Account):
    try:
        api.add_inbound_user(tag=inbound_tag, user=account, timeout=30)
    except (xray.exc.EmailExistsError, xray.exc.ConnectionError):
        pass


@threaded_function
def _remove_user_from_inbound(api: XRayAPI, inbound_tag: str, email: str):
    try:
        api.remove_inbound_user(tag=inbound_tag, email=email, timeout=30)
    except (xray.exc.EmailNotFoundError, xray.exc.ConnectionError):
        pass


@threaded_function
def _alter_inbound_user(api: XRayAPI, inbound_tag: str, account: Account):
    try:
        api.remove_inbound_user(tag=inbound_tag, email=account.email, timeout=30)
    except (xray.exc.EmailNotFoundError, xray.exc.ConnectionError):
        pass
    try:
        api.add_inbound_user(tag=inbound_tag, user=account, timeout=30)
    except (xray.exc.EmailExistsError, xray.exc.ConnectionError):
        pass


def add_user(dbuser: "DBUser"):
    user = UserResponse.model_validate(dbuser)
    email = f"{dbuser.id}.{dbuser.username}"

    for proxy_type, inbound_tags in user.inbounds.items():
        for inbound_tag in inbound_tags:
            inbound = xray.config.inbounds_by_tag.get(inbound_tag, {})

            try:
                proxy_settings = user.proxies[proxy_type].dict(no_obj=True)
            except KeyError:
                pass
            account = proxy_type.account_model(email=email, **proxy_settings)

            # XTLS currently only supports transmission methods of TCP and mKCP
            if getattr(account, 'flow', None) and (
                inbound.get('network', 'tcp') not in ('tcp', 'kcp')
                or
                (
                    inbound.get('network', 'tcp') in ('tcp', 'kcp')
                    and
                    inbound.get('tls') not in ('tls', 'reality')
                )
                or
                inbound.get('header_type') == 'http'
            ):
                account.flow = XTLSFlows.NONE

            _add_user_to_inbound(xray.api, inbound_tag, account)  # main core
            for node in list(xray.nodes.values()):
                if getattr(node, 'live_user_reconcile', False):
                    continue
                if node.connected and node.started:
                    _add_user_to_inbound(node.api, inbound_tag, account)


def remove_user(dbuser: "DBUser"):
    email = f"{dbuser.id}.{dbuser.username}"

    for inbound_tag in xray.config.inbounds_by_tag:
        _remove_user_from_inbound(xray.api, inbound_tag, email)
        for node in list(xray.nodes.values()):
            if getattr(node, 'live_user_reconcile', False):
                continue
            if node.connected and node.started:
                _remove_user_from_inbound(node.api, inbound_tag, email)


def update_user(dbuser: "DBUser"):
    user = UserResponse.model_validate(dbuser)
    email = f"{dbuser.id}.{dbuser.username}"

    active_inbounds = []
    for proxy_type, inbound_tags in user.inbounds.items():
        for inbound_tag in inbound_tags:
            active_inbounds.append(inbound_tag)
            inbound = xray.config.inbounds_by_tag.get(inbound_tag, {})

            try:
                proxy_settings = user.proxies[proxy_type].dict(no_obj=True)
            except KeyError:
                pass
            account = proxy_type.account_model(email=email, **proxy_settings)

            # XTLS currently only supports transmission methods of TCP and mKCP
            if getattr(account, 'flow', None) and (
                inbound.get('network', 'tcp') not in ('tcp', 'kcp')
                or
                (
                    inbound.get('network', 'tcp') in ('tcp', 'kcp')
                    and
                    inbound.get('tls') not in ('tls', 'reality')
                )
                or
                inbound.get('header_type') == 'http'
            ):
                account.flow = XTLSFlows.NONE

            _alter_inbound_user(xray.api, inbound_tag, account)  # main core
            for node in list(xray.nodes.values()):
                if getattr(node, 'live_user_reconcile', False):
                    continue
                if node.connected and node.started:
                    _alter_inbound_user(node.api, inbound_tag, account)

    for inbound_tag in xray.config.inbounds_by_tag:
        if inbound_tag in active_inbounds:
            continue
        # remove disabled inbounds
        _remove_user_from_inbound(xray.api, inbound_tag, email)
        for node in list(xray.nodes.values()):
            if getattr(node, 'live_user_reconcile', False):
                continue
            if node.connected and node.started:
                _remove_user_from_inbound(node.api, inbound_tag, email)


def remove_node(node_id: int):
    with _node_writer_lock(node_id):
        if node_id in xray.nodes:
            try:
                # This is an explicit admin remove/disable operation. Unlike a
                # transient reconnect, it intentionally closes the remote node.
                xray.nodes[node_id].disconnect()
            except Exception:
                pass
            finally:
                try:
                    del xray.nodes[node_id]
                except KeyError:
                    pass


def add_node(dbnode: "DBNode"):
    remove_node(dbnode.id)

    tls = get_tls()
    xray.nodes[dbnode.id] = XRayNode(address=dbnode.address,
                                     port=dbnode.port,
                                     api_port=dbnode.api_port,
                                     ssl_key=tls['key'],
                                     ssl_cert=tls['certificate'],
                                     usage_coefficient=dbnode.usage_coefficient)

    return xray.nodes[dbnode.id]


def _change_node_status(node_id: int, status: NodeStatus, message: str = None, version: str = None):
    with GetDB() as db:
        try:
            dbnode = crud.get_node_by_id(db, node_id)
            if not dbnode:
                return

            if dbnode.status == NodeStatus.disabled:
                remove_node(dbnode.id)
                return

            crud.update_node_status(db, dbnode, status, message, version)
        except SQLAlchemyError:
            db.rollback()


_node_writer_locks = {}
_node_writer_locks_guard = Lock()
_health_node_operations = set()
_health_node_operations_guard = Lock()
_HEALTH_FAILURE_LIMIT = 3


def _node_writer_lock(node_id):
    """Return the one control-plane writer for a node.

    The lock covers reconnect and snapshot publication so a health tick cannot
    publish an older roster while another control operation is enrolling it.
    RLock also keeps explicit removal safe when it is reached while updating
    that same node's status.
    """
    with _node_writer_locks_guard:
        return _node_writer_locks.setdefault(node_id, RLock())


def _finish_health_node_operation(node_id):
    with _health_node_operations_guard:
        _health_node_operations.discard(node_id)


def _check_rest_node(node_id, node):
    """Run under the node writer lock. A timeout is not a stopped process."""
    try:
        state = node.probe_legacy_core()
        if state is None:
            _connect_node(node_id)
            return
        node.api.get_sys_stats(timeout=2)
    except (NodeAPIError, OSError, xray.exc.XrayError) as exc:
        node.health_failures += 1
        if node.health_failures in (1, _HEALTH_FAILURE_LIMIT):
            logger.warning("Node %s control check failed (%s), preserving Xray", node_id, type(exc).__name__)
        if node.health_failures == _HEALTH_FAILURE_LIMIT:
            _change_node_status(node_id, NodeStatus.error, message="Control check unavailable")
        return
    if node.health_failures >= _HEALTH_FAILURE_LIMIT:
        _change_node_status(node_id, NodeStatus.connected, version=state.get("core_version"))
    node.health_failures = 0


def _run_health_node_operation(node_id, operation, config):
    """Run one health operation without queueing behind a control-plane writer."""
    lock = _node_writer_lock(node_id)
    try:
        if not lock.acquire(blocking=False):
            return
        try:
            node = xray.nodes.get(node_id)
            if node is None:
                # The node may have been removed after the health scan.
                return
            if operation == "check" and isinstance(node, ReSTXRayNode) and not _is_snapshot_node(node):
                _check_rest_node(node_id, node)
            elif operation == "connect":
                _connect_node(node_id, config)
            elif operation == "restart":
                _restart_node(node_id, config)
            elif operation == "sync" and _is_snapshot_node(node):
                _connect_node(node_id, snapshot_only=True)
        finally:
            lock.release()
    finally:
        _finish_health_node_operation(node_id)


def schedule_health_node_operation(node_id, operation, config=None):
    """Start at most one best-effort health operation per node.

    Health checks must not create a growing queue when a node cannot be
    reached or an administrator is already reconnecting it. Explicit admin
    operations continue to use their own blocking control-plane writer.
    """
    with _health_node_operations_guard:
        if node_id in _health_node_operations:
            return False
        _health_node_operations.add(node_id)

    try:
        thread = Thread(
            target=_run_health_node_operation,
            args=(node_id, operation, config),
            daemon=True,
        )
        thread.start()
    except RuntimeError:
        _finish_health_node_operation(node_id)
        logger.warning("Cannot schedule health operation for node %s", node_id)
        return False
    return True


def _is_snapshot_node(node):
    return getattr(node, 'live_user_reconcile', False) is True


def _geo_node_config(node_id):
    if not XRAY_GEO_NODE_CONFIG_DIR:
        raise ValueError("Configure XRAY_GEO_NODE_CONFIG_DIR for managed geographic nodes")
    path = Path(XRAY_GEO_NODE_CONFIG_DIR) / f"{node_id}.json"
    config = XRayConfig(path)
    if not config.inbounds or any(
        inbound["protocol"] != "vless" or config.get_inbound(inbound["tag"])["settings"]["clients"]
        for inbound in config.inbounds
    ):
        raise ValueError("A geographic node needs dedicated VLESS inbounds without static accounts")
    return config.include_db_users(geo_vless=True)


def _connect_node(node_id, config=None, snapshot_only=False):
    with _node_writer_lock(node_id):
        with GetDB() as db:
            dbnode = crud.get_node_by_id(db, node_id)

        if not dbnode:
            return

        node = xray.nodes.get(dbnode.id)
        if node is None:
            if snapshot_only:
                return
            node = add_node(dbnode)
        elif not _is_snapshot_node(node) and not node.connected:
            # Legacy nodes retain their previous disconnect/recreate behavior.
            # A REST node before its first handshake is kept long enough to
            # learn its capability without an accidental /disconnect.
            if not (isinstance(node, ReSTXRayNode) and not node.user_sync_known):
                node = add_node(dbnode)

        try:
            # /connect is the capability boundary. Snapshot health work never
            # starts an unhandshaken node, while ordinary enrollment may do so.
            if isinstance(node, ReSTXRayNode) and not node.connected:
                if snapshot_only and not node.user_sync_known:
                    return
                node.connect()

            if snapshot_only and not _is_snapshot_node(node):
                return

            if not snapshot_only:
                _change_node_status(node_id, NodeStatus.connecting)
                logger.info(f"Connecting to \"{dbnode.name}\" node")

            if _is_snapshot_node(node):
                # Never reuse the startup/previous-health config for a managed
                # node: /start is the authoritative full roster publication.
                config = _geo_node_config(node_id)
            elif config is None:
                config = xray.config.include_db_users()

            response = node.start(config)
            if not snapshot_only or dbnode.status != NodeStatus.connected:
                # The REST acknowledgement already contains the version. An
                # extra request used to mark a healthy core failed on timeout.
                version = response.get("core_version") if isinstance(response, dict) else None
                version = version or node.get_version()
                _change_node_status(node_id, NodeStatus.connected, version=version)
                if isinstance(node, ReSTXRayNode):
                    node.health_failures = 0
                logger.info(f"Connected to \"{dbnode.name}\" node, xray run on v{version}")

        except Exception as e:
            if isinstance(node, ReSTXRayNode) and not _is_snapshot_node(node) and (
                isinstance(e, OSError) or (isinstance(e, NodeAPIError) and e.status_code == 0)
            ):
                # If the acknowledgement was lost, verify both APIs on the
                # next check before clearing the error, without a second start.
                node.health_failures = _HEALTH_FAILURE_LIMIT
            _change_node_status(node_id, NodeStatus.error, message=str(e))
            logger.info(f"Unable to connect to \"{dbnode.name}\" node")


@threaded_function
def connect_node(node_id, config=None):
    _connect_node(node_id, config)


@threaded_function
def sync_node_users(node_id):
    """Publish a fresh roster to a node that opted into snapshot sync."""
    lock = _node_writer_lock(node_id)
    if not lock.acquire(blocking=False):
        return
    try:
        if _is_snapshot_node(xray.nodes.get(node_id)):
            _connect_node(node_id, snapshot_only=True)
    finally:
        lock.release()


@threaded_function
def restart_node(node_id, config=None, *, users_only=False):
    _restart_node(node_id, config, users_only=users_only)


def _restart_node(node_id, config=None, *, users_only=False):
    with _node_writer_lock(node_id):
        with GetDB() as db:
            dbnode = crud.get_node_by_id(db, node_id)

        if not dbnode:
            return

        try:
            node = xray.nodes[dbnode.id]
        except KeyError:
            node = add_node(dbnode)

        if users_only and _is_snapshot_node(node):
            return _connect_node(node_id, snapshot_only=True)

        if not _is_snapshot_node(node) and not node.connected:
            return _connect_node(node_id, config)

        try:
            logger.info(f"Restarting Xray core of \"{dbnode.name}\" node")

            if _is_snapshot_node(node):
                config = _geo_node_config(node_id)
            elif config is None:
                config = xray.config.include_db_users()

            node.restart(config)
            logger.info(f"Xray core of \"{dbnode.name}\" node restarted")
        except Exception as e:
            _change_node_status(node_id, NodeStatus.error, message=str(e))
            logger.info(f"Unable to restart node {node_id}")
            if not _is_snapshot_node(node):
                try:
                    node.disconnect()
                except Exception:
                    pass


__all__ = [
    "add_user",
    "remove_user",
    "add_node",
    "remove_node",
    "connect_node",
    "sync_node_users",
    "restart_node",
]
