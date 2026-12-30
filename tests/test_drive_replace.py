"""Tests for RAID drive replacement wizard (issue #661)."""

import pytest
from backend.services.raid_service import parse_mdstat, _is_degraded


def test_parse_mdstat_degraded():
    mdstat = """
md0 : active raid1 sda2[0] sdb2[1](F)
  195310144 blocks [2/2] [U_]
"""
    arrays = parse_mdstat(mdstat)
    assert len(arrays) == 1
    arr = arrays[0]
    assert arr['name'] == 'md0'
    assert arr['degraded'] is True
    assert arr['active_disks'] == 2
    assert arr['total_disks'] == 2


def test_is_degraded_flag():
    arr = {
        'state': 'active',
        'members': [{'role': 'faulty'}],
        'status_flags': 'UU',
        'active_disks': 2,
        'total_disks': 2,
    }
    assert _is_degraded(arr) is True


def test_is_degraded_status_flags():
    arr = {
        'state': 'active',
        'members': [{'role': 'active'}],
        'status_flags': 'U_',
        'active_disks': 1,
        'total_disks': 2,
    }
    assert _is_degraded(arr) is True