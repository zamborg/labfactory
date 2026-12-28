import pytest

from labfactory.kernel.store import Store
from labfactory.kernel.workspace import Workspace


@pytest.fixture
def factory(tmp_path):
    store = Store(tmp_path / "data")
    workspace = Workspace(store.data_dir / "labs" / "lab")
    workspace.initialize()
    workspace.create_agent("pi", "Lead the lab.")
    with store.transaction():
        store.insert(
            "lab", id="lab", name="Test lab", state="active",
            pi_agent_id="pi", workspace_path=str(workspace.path),
        )
        store.insert(
            "agent", id="pi", lab_id="lab", kind="bot", parent_id=None, name="PI",
            harness="fake", state="idle",
        )
    yield store, workspace
    store.close()
