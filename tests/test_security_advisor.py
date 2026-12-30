from backend.services.security_advisor_service import run_scan, get_checks, apply_fix, CHECK_DEFS

def test_check_definitions():
    assert len(CHECK_DEFS) >= 10

def test_run_scan_returns_checks():
    data = run_scan()
    assert data.get("last_scan") is not None
    assert "checks" in data
    assert len(data["checks"]) >= 10

def test_get_checks_score_range():
    data = get_checks()
    score = data["score"]
    assert isinstance(score, int)
    assert 0 <= score <= 100

def test_apply_fix_unknown():
    res = apply_fix("nonexistent_check")
    assert res["ok"] is False

def test_checks_structure():
    data = get_checks()
    for chk in data["checks"]:
        assert "id" in chk
        assert "title" in chk
        assert "passed" in chk
        assert "weight" in chk
        assert "fixable" in chk