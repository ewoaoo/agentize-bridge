from concurrent.futures import ThreadPoolExecutor
import threading

import pytest


class _Service:
    def __init__(self, tag: str):
        self.tag = tag


# ==================== 1. 注册、解析与注销生命周期 ====================

def test_register_preserves_exact_instance_and_rejects_overwrite(container):
    original = _Service("first")
    replacement = _Service("second")

    container.register("svc", original)
    assert container.resolve("svc") is original

    # 重名注册必须拒绝，且绝不能覆盖已有实例
    with pytest.raises(ValueError):
        container.register("svc", replacement)

    assert container.resolve("svc") is original


def test_resolve_missing_raises_key_error(container):
    with pytest.raises(KeyError):
        container.resolve("missing")


def test_unregister_is_idempotent_isolated_and_allows_reregistration(container):
    kept = _Service("kept")
    first = _Service("first")
    second = _Service("second")

    container.register("kept", kept)
    container.register("target", first)

    # 注销不存在的键安全且不干扰其他实例
    container.unregister("never_existed")
    assert container.resolve("kept") is kept

    # 注销已存在键后不可解析，但允许重新注册新实例，且不影响其他键
    container.unregister("target")
    with pytest.raises(KeyError):
        container.resolve("target")
    assert container.resolve("kept") is kept

    container.register("target", second)
    assert container.resolve("target") is second


# ==================== 2. 并发安全不变量 ====================

def test_concurrent_registration_succeeds_exactly_once_and_keeps_winner(container):
    workers = 10
    barrier = threading.Barrier(workers)

    def attempt(index: int):
        instance = _Service(f"worker-{index}")
        barrier.wait(timeout=5)
        try:
            container.register("shared", instance)
            return ("ok", instance)
        except ValueError:
            return ("duplicate", None)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        outcomes = list(pool.map(attempt, range(workers)))

    winners = [instance for status, instance in outcomes if status == "ok"]
    duplicates = [status for status, _ in outcomes if status == "duplicate"]

    assert len(winners) == 1
    assert len(duplicates) == workers - 1
    assert container.resolve("shared") is winners[0]
