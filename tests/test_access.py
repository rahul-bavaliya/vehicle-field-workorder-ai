"""Optional access code for public field-test URLs."""


def test_open_when_no_code_is_set(client):
    assert client.get("/").json()["access_code_required"] is False
    assert client.post("/live/sessions", json={}).status_code == 200


def test_code_required_when_set(client, monkeypatch):
    monkeypatch.setenv("VFW_ACCESS_CODE", "field-42")
    # Pages and the status endpoint stay public so the phone can load and ask for the code.
    for path in ("/", "/live", "/capture", "/workorders"):
        assert client.get(path).status_code == 200, path
    assert client.get("/").json()["access_code_required"] is True

    assert client.post("/live/sessions", json={}).status_code == 401
    assert client.post("/live/sessions", json={}, headers={"X-Access-Code": "wrong"}).status_code == 401
    sid = client.post("/live/sessions", json={}, headers={"X-Access-Code": "field-42"}).json()["session_id"]
    # Links opened in a new tab (recordings) pass it as ?code=.
    assert client.get(f"/live/sessions/{sid}?code=field-42").status_code == 200
    assert client.get("/memory/workorders").status_code == 401


def test_cors_preflight_and_401_keep_cors_headers(client, monkeypatch):
    monkeypatch.setenv("VFW_ACCESS_CODE", "field-42")
    pre = client.options("/live/sessions", headers={
        "Origin": "https://example.com", "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "x-access-code,content-type"})
    assert pre.status_code == 200
    denied = client.post("/live/sessions", json={}, headers={"Origin": "https://example.com"})
    assert denied.status_code == 401 and denied.headers.get("access-control-allow-origin") == "*"
