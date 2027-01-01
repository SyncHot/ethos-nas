from backend.services.network_advanced_service import (
    create_bond,
    list_bonds,
    delete_bond,
    create_vlan,
    list_vlans,
    delete_vlan,
    add_route,
    list_routes,
    delete_route,
    AdvancedNetworkError,
)
import threading
from backend.services.network_advanced_service import _store


def test_bond_crud():
    name = "bond0"
    try:
        delete_bond(name)
    except AdvancedNetworkError:
        pass
    create_bond(name, "active-backup", ["eth0", "eth1"])
    bonds = list_bonds()
    assert any(b["name"] == name for b in bonds)
    delete_bond(name)
    bonds = list_bonds()
    assert not any(b["name"] == name for b in bonds)


def test_vlan_crud():
    name = "vlan100"
    try:
        delete_vlan(name)
    except AdvancedNetworkError:
        pass
    create_vlan(name, "eth0", 100)
    vlans = list_vlans()
    assert any(v["name"] == name for v in vlans)
    delete_vlan(name)


def test_route_crud():
    rid = "r1"
    try:
        delete_route(rid)
    except AdvancedNetworkError:
        pass
    add_route(rid, "10.0.0.0/24", "192.168.1.1", "eth0")
    routes = list_routes()
    assert any(r["id"] == rid for r in routes)
    delete_route(rid)


def test_bond_validation():
    # invalid name
    try:
        create_bond("bad name!", "active-backup", ["eth0"])
        assert False, "should reject name"
    except AdvancedNetworkError as e:
        assert "name must match" in str(e)
    # invalid mode
    try:
        create_bond("bond1", "invalid-mode", ["eth0"])
        assert False
    except AdvancedNetworkError as e:
        assert "mode must be one of" in str(e)
    # invalid mtu
    try:
        create_bond("bond2", "active-backup", ["eth0"], mtu=500)
        assert False
    except AdvancedNetworkError as e:
        assert "mtu must be between" in str(e)
    # valid
    try:
        delete_bond("bond2")
    except AdvancedNetworkError:
        pass
    create_bond("bond2", "active-backup", ["eth0"], mtu=1500)
    delete_bond("bond2")


def test_vlan_validation():
    # vid out of range
    try:
        create_vlan("vlan1", "eth0", 0)
        assert False
    except AdvancedNetworkError as e:
        assert "vid must be between" in str(e)
    try:
        create_vlan("vlan2", "eth0", 5000)
        assert False
    except AdvancedNetworkError as e:
        assert "vid must be between" in str(e)
    # mtu out of range
    try:
        create_vlan("vlan3", "eth0", 100, mtu=10000)
        assert False
    except AdvancedNetworkError as e:
        assert "mtu must be between" in str(e)
    # name invalid
    try:
        create_vlan("bad name!", "eth0", 100)
        assert False
    except AdvancedNetworkError as e:
        assert "name must match" in str(e)


def test_route_validation():
    # invalid CIDR
    try:
        add_route("r2", "10.0.0.0/33", "192.168.1.1", "eth0")
        assert False
    except AdvancedNetworkError as e:
        assert "dst must be a valid IPv4 CIDR" in str(e)
    # invalid gateway
    try:
        add_route("r3", "10.0.0.0/24", "999.1.1.1", "eth0")
        assert False
    except AdvancedNetworkError as e:
        assert "gateway must be a valid IPv4 address" in str(e)
    # invalid dev name
    try:
        add_route("r4", "10.0.0.0/24", "192.168.1.1", "bad dev!")
        assert False
    except AdvancedNetworkError as e:
        assert "dev must match" in str(e)


def test_no_shell_injection(monkeypatch):
    # ensure validation blocks shell metacharacters and no subprocess is invoked
    import subprocess

    calls = []

    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))
        raise RuntimeError("subprocess should not be called")

    monkeypatch.setattr(subprocess, "run", fake_run)
    # ensure validation blocks shell metacharacters
    for bad_name in ["x; touch /tmp/pwn", "$(id)", "`whoami`"]:
        try:
            create_bond(bad_name, "active-backup", ["eth0"])
            assert False, f"should reject {bad_name}"
        except AdvancedNetworkError:
            pass
    assert calls == [], "subprocess.run was called despite validation"
    # state unchanged for a valid name that previously existed
    try:
        delete_bond("bond_inj")
    except AdvancedNetworkError:
        pass
    create_bond("bond_inj", "active-backup", ["eth0"])
    # attempt with bad name should not create entry
    bonds = list_bonds()
    assert any(b["name"] == "bond_inj" for b in bonds)
    delete_bond("bond_inj")


def test_duplicate_conflict():
    try:
        delete_bond("bond_dup")
    except AdvancedNetworkError:
        pass
    create_bond("bond_dup", "active-backup", ["eth0"])
    try:
        create_bond("bond_dup", "active-backup", ["eth0"])
        assert False
    except AdvancedNetworkError as e:
        assert "exists" in str(e)
    delete_bond("bond_dup")


def test_atomic_concurrent_creates():
    # clean slate
    for n in ["bond_a", "bond_b", "bond_c"]:
        try:
            delete_bond(n)
        except AdvancedNetworkError:
            pass
    errors = []

    def worker(name):
        try:
            create_bond(name, "active-backup", ["eth0"])
        except AdvancedNetworkError as e:
            errors.append(str(e))

    threads = [threading.Thread(target=worker, args=(f"bond_{i}",)) for i in ["a", "b", "c"]]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    bonds = list_bonds()
    names = {b["name"] for b in bonds}
    assert "bond_a" in names and "bond_b" in names and "bond_c" in names
    # cleanup
    for n in ["bond_a", "bond_b", "bond_c"]:
        try:
            delete_bond(n)
        except AdvancedNetworkError:
            pass
