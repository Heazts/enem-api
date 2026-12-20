from __future__ import annotations

import json
from argparse import Namespace
from types import SimpleNamespace

from importer.__main__ import cmd_issue_key


def test_admin_key_cli_prints_a_verifiable_key_once(session, capsys, monkeypatch):
    import importer.__main__ as cli
    from app.security.api_keys import verify_api_key

    pepper = "test-cli-pepper-with-at-least-32-characters"
    monkeypatch.setattr(cli, "get_settings", lambda: SimpleNamespace(api_key_pepper=pepper))

    assert cmd_issue_key(Namespace(name="review key", scopes="admin")) == 0
    output = capsys.readouterr().out
    payload = json.loads(output)

    assert payload["scopes"] == ["admin"]
    record = verify_api_key(
        session,
        payload["api_key"],
        pepper,
    )
    assert record is not None
    assert record.name == "review key"
