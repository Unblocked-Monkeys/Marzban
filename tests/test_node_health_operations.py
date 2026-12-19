from unittest.mock import Mock, patch

from app import xray
from app.jobs import record_usages
from app.models.node import NodeStatus
from app.xray import operations
from app.xray.node import NodeAPIError, ReSTXRayNode


def test_health_reconnect_schedules_one_worker_while_prior_attempt_is_pending():
    started = []

    class PendingThread:
        def __init__(self, *, target, args, daemon):
            self.target = target
            self.args = args
            self.daemon = daemon

        def start(self):
            started.append(self)

    node_id = 987654
    operations._finish_health_node_operation(node_id)
    with patch("app.xray.operations.Thread", PendingThread):
        assert operations.schedule_health_node_operation(node_id, "connect")
        for _ in range(20):
            assert not operations.schedule_health_node_operation(node_id, "connect")
        assert len(started) == 1
        started[0].target(*started[0].args)
        assert operations.schedule_health_node_operation(node_id, "connect")
        started[1].target(*started[1].args)


def test_rest_health_preserves_running_core_and_recovers_confirmed_stops():
    node = object.__new__(ReSTXRayNode)
    node._session_id = "test"
    node._live_user_reconcile = False
    node.health_failures = 0
    node._api = Mock()
    node._api.get_sys_stats.side_effect = [xray.exc.TimeoutError("timeout"), None]
    node.make_request = Mock(side_effect=[
        NodeAPIError(0, "timeout"), {}, NodeAPIError(0, "timeout"),
        {}, {"started": True}, {}, {"started": True, "core_version": "test"},
        {}, {"started": False}, NodeAPIError(403, "Session ID mismatch."),
    ])
    with patch.dict(xray.nodes, {1: node}), patch.object(operations, "_connect_node") as connect, \
            patch.object(operations, "_restart_node") as restart, patch.object(operations, "_change_node_status") as status:
        for _ in range(4):
            operations._run_health_node_operation(1, "check", None)
        assert [c.args[1] for c in status.call_args_list] == [NodeStatus.error, NodeStatus.connected]
        connect.assert_not_called()
        for count in (1, 2):
            operations._run_health_node_operation(1, "check", None)
            assert connect.call_count == count
        restart.assert_not_called()


def test_usage_timeout_does_not_skip_other_nodes():
    broken = object.__new__(ReSTXRayNode)
    broken._session_id = "test"
    broken.make_request = Mock(side_effect=[{}, NodeAPIError(0, "timeout")])
    healthy = Mock(connected=True, started=True, usage_coefficient=1)
    healthy.api.get_outbounds_stats.return_value = []
    with patch.dict(xray.nodes, {1: broken, 2: healthy}, clear=True), patch.object(xray, "api") as main:
        main.get_outbounds_stats.return_value = []
        record_usages.record_node_usages()
        healthy.api.get_outbounds_stats.assert_called_once_with(reset=True, timeout=10)
