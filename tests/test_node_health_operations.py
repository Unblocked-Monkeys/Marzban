from unittest.mock import patch

from app.xray import operations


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
