import pytest

import lieer


def test_update_translation_list(gmi):
    l = lieer.Local(gmi)
    l.update_translation_list_with_overlay(["a", "1", "b", "2"])
    assert l.translate_labels["a"] == "1"
    assert l.translate_labels["b"] == "2"
    assert l.labels_translate["1"] == "a"
    assert l.labels_translate["2"] == "b"

    with pytest.raises(Exception):
        l.update_translation_list_with_overlay(["a", "1", "b", "2", "c"])


def test_read_only_round_trip(tmp_path):
    config_f = str(tmp_path / ".gmailieer.json")
    c = lieer.Local.Config(config_f)
    assert c.read_only is False

    c.set_read_only(True)
    assert lieer.Local.Config(config_f).read_only is True
