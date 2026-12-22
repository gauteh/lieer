from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call

import pytest

from lieer import Gmailieer, Local, Remote
from lieer.resume import ResumePull


@pytest.mark.parametrize("resume_id", [None, 90], ids=["fresh", "resumed"])
def test_full_pull_catches_changes_after_its_start(tmp_path, monkeypatch, resume_id):
    gmi = Gmailieer()
    gmi.args = SimpleNamespace(quiet=True)
    gmi.dry_run = gmi.verbose = False
    gmi.credentials_file = None
    gmi.resume = resume_id is not None
    gmi.limit = None
    config = SimpleNamespace(
        account="me",
        config_f=tmp_path / "config.json",
        ignore_remote_labels=[],
        remove_local_messages=False,
    )
    state = Local.State(str(tmp_path / "state.json"), config)
    gmi.local = SimpleNamespace(
        loaded=True,
        config=config,
        state=state,
        wd=tmp_path,
        has=lambda gid: gid == "existing",
        update_tags=Mock(),
    )
    gmi.get_content = Mock(side_effect=[[], ["arrived"]])
    gmi.get_meta = Mock()
    database = MagicMock()
    database.return_value.__enter__.return_value.revision.return_value.rev = 1
    monkeypatch.setattr("lieer.gmailieer.notmuch2.Database", database)

    resume_file = str(tmp_path / ".resume-pull.gmailieer.json")
    if resume_id is not None:
        ResumePull.new(resume_file, resume_id).update(["existing"])

    gmi.remote = Remote(gmi)
    gmi.remote.authorized = True
    gmi.remote.service = Mock()
    users = gmi.remote.service.users.return_value
    current_id = 100
    relabeled = {"id": "existing", "labelIds": ["STARRED"]}
    changes = [
        {"id": "95", "labelsAdded": [{"message": relabeled}]},
        {"id": "110", "messagesAdded": [{"message": {"id": "arrived"}}]},
    ]

    def list_messages():
        nonlocal current_id
        current_id = 110
        return {"messages": [{"id": "existing"}], "resultSizeEstimate": 1}

    def list_history(*, userId, startHistoryId):
        records = [
            change
            for change in changes
            if startHistoryId < int(change["id"]) <= current_id
        ]
        return Mock(
            execute=Mock(
                return_value={"historyId": str(current_id), "history": records}
            )
        )

    users.getProfile.return_value.execute.side_effect = lambda: {
        "historyId": str(current_id)
    }
    users.messages.return_value.list.return_value.execute.side_effect = list_messages
    history = users.history.return_value.list
    history.side_effect = list_history

    gmi.full_pull()
    if resume_id is None:
        assert Local.State(state.state_f, config).last_historyId == 100
        gmi.partial_pull()

    assert gmi.get_content.call_args_list == [call(["existing"]), call(["arrived"])]
    assert history.call_args.kwargs["startHistoryId"] == (resume_id or 100)
    assert gmi.get_meta.call_args.args[0] == (["existing"] if resume_id is None else [])
    if resume_id is not None:
        assert gmi.local.update_tags.call_args.args[0] == relabeled
    assert Local.State(state.state_f, config).last_historyId == 110
