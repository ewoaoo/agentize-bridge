from fastapi import HTTPException
import pytest

from agentize_bridge._runtime.queues import CommandQueue


# ==================== 1. 容量配置合法性 ====================

@pytest.mark.parametrize("bad_maxsize", [0, -1, -10])
def test_queue_rejects_non_positive_maxsize(bad_maxsize):
    with pytest.raises(ValueError):
        CommandQueue(maxsize=bad_maxsize)


# ==================== 2. FIFO 顺序与独立 Future 配对 ====================

def test_queue_preserves_fifo_order_and_delivers_results_to_matching_futures():
    queue = CommandQueue(maxsize=3)

    f1 = queue.submit("first", {"v": 1})
    f2 = queue.submit("second", {"v": 2})
    f3 = queue.submit("third", {"v": 3})

    assert len({f1, f2, f3}) == 3

    req1 = queue.get_nowait()
    req2 = queue.get_nowait()
    req3 = queue.get_nowait()

    assert [(req1.name, req1.arguments), (req2.name, req2.arguments), (req3.name, req3.arguments)] == [
        ("first", {"v": 1}),
        ("second", {"v": 2}),
        ("third", {"v": 3}),
    ]

    # 对每条请求独立回填结果/异常，验证 Future 配对无串线
    req2.future.set_exception(RuntimeError("second failed"))
    req1.future.set_result("ok-1")
    req3.future.set_result("ok-3")

    assert f1.result(timeout=1) == "ok-1"
    with pytest.raises(RuntimeError, match="second failed"):
        f2.result(timeout=1)
    assert f3.result(timeout=1) == "ok-3"


# ==================== 3. 满队列拒收、不污染已排队项且消费后恢复 ====================

def test_full_queue_rejects_immediately_without_corrupting_queued_items_and_recovers():
    queue = CommandQueue(maxsize=2)

    f1 = queue.submit("first", {"step": 1})
    f2 = queue.submit("second", {"step": 2})

    with pytest.raises(HTTPException) as exc_info:
        queue.submit("overflow", {"step": 3})

    assert exc_info.value.status_code == 503

    # 溢出后已排队项完好无损，消费腾出槽位后可立即恢复提交
    req1 = queue.get_nowait()
    assert req1.name == "first"
    assert req1.future is f1

    f3 = queue.submit("recovered", {"step": 4})
    req2 = queue.get_nowait()
    req3 = queue.get_nowait()
    assert (req2.name, req2.future) == ("second", f2)
    assert (req3.name, req3.future) == ("recovered", f3)
