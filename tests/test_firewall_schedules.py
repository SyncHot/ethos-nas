"""Firewall schedules and service profiles tests."""
import datetime
import sys
sys.path.insert(0, '/home/marcin/ethos-nas-repo')
from backend.services.access_control_service import (
    load_firewall_schedules,
    save_firewall_schedules,
    is_schedule_active,
    get_service_profile,
    preview_effective_rules,
)
from backend.config import settings
import tempfile, shutil
from pathlib import Path

def test_service_profile_ports():
    profile = get_service_profile('wireguard')
    assert len(profile) == 1
    assert profile[0]['port'] == '51820'
    assert profile[0]['protocol'] == 'udp'
    print('service profile ports OK')

def test_schedule_active_window():
    sched = {
        'id': 't1',
        'enabled': True,
        'type': 'window',
        'schedule': {'start': '08:00', 'end': '18:00'}
    }
    now_inside = datetime.datetime(2026, 1, 1, 12, 0)
    now_outside = datetime.datetime(2026, 1, 1, 20, 0)
    assert is_schedule_active(sched, now_inside) is True
    assert is_schedule_active(sched, now_outside) is False
    print('schedule window active OK')

def test_schedule_store_roundtrip():
    tmp_dir = Path(tempfile.mkdtemp())
    try:
        orig_dir = settings.DATA_DIR
        settings.DATA_DIR = tmp_dir
        # reset store
        import backend.services.access_control_service as acs
        acs._schedule_store = None
        schedules = [{'id':'a','name':'test','enabled':True,'type':'window','schedule':{'start':'00:00','end':'23:59'}}]
        save_firewall_schedules(schedules)
        loaded = load_firewall_schedules()
        assert loaded == schedules
        print('schedule store roundtrip OK')
    finally:
        settings.DATA_DIR = orig_dir
        shutil.rmtree(tmp_dir)

if __name__ == '__main__':
    test_service_profile_ports()
    test_schedule_active_window()
    test_schedule_store_roundtrip()
    print('All firewall schedule tests passed')