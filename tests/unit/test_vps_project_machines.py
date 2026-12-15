"""``src/web/vps_project_machines.project_machine_map``：整表批量取「项目 → 机器」。

要点：
- 只查两遍（机器表一遍、绑定表一遍），与项目行数无关——总览有两百多个项目，不能每行查一次；
- 只认未删除的机器；
- 返回值里没有密码明文。
"""
from src.web.vps_project_machines import project_machine_map


class _CountingStore:
    def __init__(self, machines, bindings):
        self._machines = machines
        self._bindings = bindings
        self.list_calls = 0
        self.binding_calls = 0

    def list_machines(self, **_):
        self.list_calls += 1
        return self._machines

    def all_bindings(self):
        self.binding_calls += 1
        return self._bindings


def _machine(mid, share_url="https://panel.invalid/x", password="PW", deleted=False):
    return {
        "machine_id": mid, "provider": "zhanfu", "external_no": None,
        "share_url": share_url, "password": password, "note": None,
        "enabled": True, "deleted": deleted, "expires_at": None,
        "created_at": "", "updated_at": "",
    }


def test_none_store_returns_empty():
    assert project_machine_map(None) == {}


def test_queries_once_regardless_of_project_count():
    machines = [_machine(f"VPS-{i:03d}") for i in range(1, 21)]
    bindings = {f"VPS-{i:03d}": [f"PRJ-{i:03d}"] for i in range(1, 21)}
    store = _CountingStore(machines, bindings)
    out = project_machine_map(store)
    assert len(out) == 20
    assert store.list_calls == 1
    assert store.binding_calls == 1


def test_map_shape_has_no_password():
    store = _CountingStore([_machine("VPS-010")], {"VPS-010": ["PRJ-001"]})
    entry = project_machine_map(store)["PRJ-001"]
    assert entry == {
        "machine_id": "VPS-010",
        "share_url": "https://panel.invalid/x",
        "has_password": True,
        "machine_count": 1,
    }
    assert "password" not in entry
    assert "PW" not in str(entry)


def test_deleted_machine_is_ignored():
    store = _CountingStore(
        [_machine("VPS-001", deleted=True)],
        {"VPS-001": ["PRJ-001"]},
    )
    assert project_machine_map(store) == {}


def test_multiple_machines_pick_smallest_id_and_report_count():
    store = _CountingStore(
        [_machine("VPS-012"), _machine("VPS-003")],
        {"VPS-012": ["PRJ-001"], "VPS-003": ["PRJ-001"]},
    )
    entry = project_machine_map(store)["PRJ-001"]
    assert entry["machine_id"] == "VPS-003"
    assert entry["machine_count"] == 2


def test_machine_without_password_or_url():
    store = _CountingStore(
        [_machine("VPS-007", share_url="", password="")],
        {"VPS-007": ["PRJ-002"]},
    )
    entry = project_machine_map(store)["PRJ-002"]
    assert entry["share_url"] == ""
    assert entry["has_password"] is False
