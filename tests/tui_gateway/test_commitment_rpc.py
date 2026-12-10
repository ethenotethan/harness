"""Exercise installed split handlers, not only storage helpers."""
def test_installed_commitment_methods(tmp_path, monkeypatch):
    from tui_gateway import server
    monkeypatch.setattr(server, "get_hermes_home", lambda: tmp_path)
    reply = server._methods.get("commitments.list")
    assert reply is not None, "commitments.list must be installed"
    response = reply(7, {})
    assert response["result"]["commitments"] == []
    assert response["result"]["supported"] is True
