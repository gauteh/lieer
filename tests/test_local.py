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


def test_batch_settings_round_trip(tmp_path):
    config_f = str(tmp_path / ".gmailieer.json")
    c = lieer.Local.Config(config_f)
    assert c.batch_size == 50
    assert c.batch_delay == 0.0

    c.set_batch_size(15)
    c.set_batch_delay(2.5)

    c = lieer.Local.Config(config_f)
    assert c.batch_size == 15
    assert c.batch_delay == 2.5

    with pytest.raises(ValueError):
        c.set_batch_size(0)
    with pytest.raises(ValueError):
        c.set_batch_size(101)
    with pytest.raises(ValueError):
        c.set_batch_delay(-1)
