"""The payload probe must not ask about a tree inside the Hermes home.

Regression for an import-time failure that took 22 cron tests with it: ``run_agent`` imports
the bootstrap, which activates dependencies, which asks whether the running tree is a sealed
payload. On a machine whose checkout lives at ``~/.hermes/hermes-agent`` that question lands
on the real home, and the real-home guard refuses it. The guard is right to refuse (a test
must not touch the real home), and the reader cannot check-and-skip its way out either: a stat
is refused exactly like an open. So the reader must not ask at all.
"""
import json
from pathlib import Path

from hermes_constants import _account_home, _platform_default_hermes_home
from pm.environments import _hermes_home_as_text, _payload_manifest

# The account's home, derived without the reader's own anchor: this is the path the harness
# guard protects, so a reader that asks about it fails here instead of passing vacuously.
ACCOUNT_HERMES_HOME = Path(_platform_default_hermes_home({}, _account_home))


def test_a_tree_inside_the_accounts_home_is_never_probed_as_a_payload(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    assert _payload_manifest(ACCOUNT_HERMES_HOME / "hermes-agent") is None


def test_the_anchor_does_not_follow_a_repointed_harness(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    assert str(tmp_path) not in _hermes_home_as_text()


def test_a_payload_beside_its_tree_still_resolves(tmp_path):
    payload = tmp_path / "payload"
    (payload / "repo").mkdir(parents=True)
    (payload / "manifest.json").write_text(json.dumps({
        "repo": "repo",
        "venv": "venv",
        "store": "store",
        "runtime": {"commands": {"hermes": "venv/bin/hermes"}},
    }), encoding="utf-8")
    found = _payload_manifest((payload / "repo").resolve())
    assert found is not None
    assert found[1].resolve() == payload.resolve()
