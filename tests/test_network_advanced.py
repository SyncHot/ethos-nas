from backend.services.network_advanced_service import create_bond, list_bonds, delete_bond, create_vlan, list_vlans, delete_vlan, add_route, list_routes, delete_route, AdvancedNetworkError

def test_bond_crud():
    name = "bond0"
    try:
        delete_bond(name)
    except AdvancedNetworkError:
        pass
    create_bond(name, "active-backup", ["eth0","eth1"])
    bonds = list_bonds()
    assert any(b["name"]==name for b in bonds)
    delete_bond(name)
    bonds = list_bonds()
    assert not any(b["name"]==name for b in bonds)

def test_vlan_crud():
    name = "vlan100"
    try:
        delete_vlan(name)
    except AdvancedNetworkError:
        pass
    create_vlan(name, "eth0", 100)
    vlans = list_vlans()
    assert any(v["name"]==name for v in vlans)
    delete_vlan(name)

def test_route_crud():
    rid = "r1"
    try:
        delete_route(rid)
    except AdvancedNetworkError:
        pass
    add_route(rid, "10.0.0.0/24", "192.168.1.1", "eth0")
    routes = list_routes()
    assert any(r["id"]==rid for r in routes)
    delete_route(rid)