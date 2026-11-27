import pytest

from exactcut.errors import ValidationError
from exactcut.naming import build_material_filename, validate_material_filename


def test_author_is_creator1():
    filename = build_material_filename("20260902", "typezxraw", "张三", "AGENT", 1, "101460")
    assert filename == "20260902_typezxraw_张三_agent_1_#101460#.mp4"
    assert validate_material_filename(filename)["creator1"] == "张三"


def test_author_cannot_contain_underscore():
    with pytest.raises(ValidationError):
        build_material_filename("20260902", "typezxraw", "张_三", "AGENT", 1, "101460")


def test_multilingual_filename_suffix_and_legacy_compatibility():
    en_name = build_material_filename("20261127", "typezxraw", "徐明飞", "agent", 1, "101692", subtitle_language="en")
    ja_name = build_material_filename("20261127", "typezxraw", "徐明飞", "agent", 1, "101692", subtitle_language="ja")
    ko_name = build_material_filename("20261127", "typezxraw", "徐明飞", "agent", 1, "101692", subtitle_language="ko")
    assert en_name == "20261127_typezxraw_徐明飞_agent_1_#101692#.mp4"
    assert ja_name == "20261127_typezxraw_徐明飞_agent_1_#101692#_ja.mp4"
    assert ko_name == "20261127_typezxraw_徐明飞_agent_1_#101692#_ko.mp4"
    assert validate_material_filename(en_name)["lang"] == "en"
    assert validate_material_filename(ja_name)["lang"] == "ja"
    assert validate_material_filename(ko_name)["lang"] == "ko"
    assert validate_material_filename(ja_name)["novel_id"] == "101692"
    with pytest.raises(ValidationError):
        validate_material_filename("20261127_typezxraw_徐明飞_agent_1_#101692#_fr.mp4")

