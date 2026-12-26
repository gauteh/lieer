import types

import notmuch2
import pytest

import lieer


class StopPush(Exception):
    pass


@pytest.mark.parametrize("mail_root", ["mail", "."])
def test_push_finds_changed_messages(tmp_path, monkeypatch, mail_root):
    """Tags changed locally are pushed, also if the mail dir is the notmuch root."""
    for d in ("cur", "new", "tmp"):
        (tmp_path / "mail" / d).mkdir(parents=True)
    fname = tmp_path / "mail" / "cur" / "0123456789abcdef:2,"
    fname.write_text("From: a@example.org\nMessage-ID: <1@example.org>\n\nhi\n")
    (tmp_path / ".gmailieer.json").write_text('{"account": "me"}')

    root = (tmp_path / "mail") if mail_root == "mail" else tmp_path
    config = tmp_path / "notmuch-config"
    config.write_text(f"[database]\npath={root}\n")
    monkeypatch.setenv("NOTMUCH_CONFIG", str(config))
    monkeypatch.chdir(tmp_path)

    with notmuch2.Database.create(root) as db:
        db.add(fname)

    gmi = lieer.Gmailieer()
    gmi.dry_run = gmi.verbose = False
    gmi.limit = None
    gmi.local = lieer.Local(gmi)
    gmi.local.load_repository()

    pushed = []

    def get_messages(gids, _cb, _format):
        pushed.extend(gids)
        raise StopPush

    gmi.remote = types.SimpleNamespace(get_messages=get_messages)
    gmi.bar_create = lambda **kwargs: None

    with pytest.raises(StopPush):
        gmi.push(None, setup=True)

    assert pushed == ["0123456789abcdef"]
