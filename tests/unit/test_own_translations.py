"""The translations of the words that only this version has, next to those of janeczku/calibre-web."""
import os
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest
from babel.messages.mofile import read_mo, write_mo
from babel.messages.pofile import read_po
from flask import Flask
from flask_babel import get_translations, gettext
from jinja2 import Environment

import cps

cps.cli_param.gd_path = os.devnull

from cps import app, cw_babel

CPS = Path(cps.__file__).parent
OWN = CPS / "translations_iiab"
THEIRS = CPS / "translations"
LANGUAGES = sorted(path.name for path in OWN.iterdir() if path.is_dir())


def script():
    loader = SourceFileLoader("update_translations", str(CPS.parent / "scripts/update-translations"))
    module = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def read(path, reader=read_po):
    with open(path, "rb") as file:
        return reader(file)


def page_in(language, folders=None):
    """A request of somebody who reads this language, with the folders that Calibre-Web itself uses."""
    site = Flask("site", root_path=str(CPS))
    site.config["BABEL_TRANSLATION_DIRECTORIES"] = folders or app.config["BABEL_TRANSLATION_DIRECTORIES"]
    cw_babel.babel.init_app(site, locale_selector=lambda: language)
    return site.test_request_context()


def test_the_menu_is_in_french():
    with page_in("fr"):
        assert [gettext(word) for word in ("All Media", "Videos", "Audio", "Images", "Hot", "Top Rated", "Unread")] == [
            "Tous les médias", "Vidéos", "Audio", "Images", "Populaires", "Les mieux notés", "Non lu"]
        # and what janeczku/calibre-web translates still is
        assert gettext("Books") == "Livres"


def test_a_word_without_a_translation_stays_in_english():
    with page_in("de"):
        assert [gettext("Videos"), gettext("Books")] == ["Videos", "Bücher"]


def test_each_language_is_offered_once():
    with page_in("en"):
        offered = [str(language) for language in cw_babel.get_available_locale()]

    assert sorted(offered) == sorted({"en"} | {path.name for path in THEIRS.iterdir()} | set(LANGUAGES))


def test_a_language_without_own_words_keeps_its_plurals(tmp_path):
    folders = app.config["BABEL_TRANSLATION_DIRECTORIES"].replace("translations_iiab", str(tmp_path))

    with page_in("ru", folders):
        assert [get_translations().plural(number) for number in (1, 2, 5)] == [0, 1, 2]
        assert gettext("Books") == "Книги"


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_files_of_a_language_agree(language):
    folder = OWN / language / "LC_MESSAGES"
    source, compiled = read(folder / "messages.po"), read(folder / "messages.mo", read_mo)

    assert script().words(compiled) == script().translated(source)
    for message in source:
        if message.id:
            assert not any(script().forms(message.string)) or not script().mistakes(message, source), message.id
    assert source.num_plurals == read(THEIRS / language / "LC_MESSAGES/messages.po").num_plurals


@pytest.fixture
def tree(tmp_path):
    """A small Calibre-Web: janeczku's list has "Books", and the code has four words more."""
    def write(name, text):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    write("messages.pot", 'msgid ""\nmsgstr ""\n\nmsgid "Books"\nmsgstr ""\n')
    write("cps/web.py", '_("Books"); N_("Videos"); lazy_gettext("Audio"); ngettext("%(num)s task", "%(num)s tasks", 2)\n')
    write("cps/themes/standard/templates/page.html", "{{ _('Watch') }}")
    write("cps/translations/ru/LC_MESSAGES/messages.po", 'msgid ""\nmsgstr ""\n"Language: ru\\n"\n'
          '"Plural-Forms: nplurals=3; plural=(n==1 ? 0 : n<5 ? 1 : 2);\\n"\n')
    compile_theirs(tmp_path)
    return tmp_path


def compile_theirs(root):
    theirs = root / "cps/translations/ru/LC_MESSAGES/messages.po"
    with open(theirs.with_suffix(".mo"), "wb") as file:
        write_mo(file, read(theirs))


def state(folder):
    return {path: (path.stat().st_mtime_ns, path.read_bytes()) for path in folder.rglob("*") if path.is_file()}


def test_the_script_lists_the_words_that_only_the_code_has(tree):
    script().update(tree, ["ru"])

    words = [message.id for message in read(tree / "cps/translations_iiab/messages.pot") if message.id]
    russian = read(tree / "cps/translations_iiab/ru/LC_MESSAGES/messages.po")
    assert words == [("%(num)s task", "%(num)s tasks"), "Audio", "Videos", "Watch"]
    assert [message.id for message in russian if message.id] == words
    assert russian.num_plurals == 3


def test_the_script_keeps_translations_and_follows_the_code(tree):
    script().update(tree, ["ru"])
    russian = tree / "cps/translations_iiab/ru/LC_MESSAGES/messages.po"
    text = russian.read_text(encoding="utf-8")
    for empty, filled in (('msgid "Videos"\nmsgstr ""', 'msgid "Videos"\nmsgstr "Видео"'),
                          ('msgid "Audio"\nmsgstr ""', 'msgid "Audio"\nmsgstr "Аудио"'),
                          ('msgstr[0] ""\nmsgstr[1] ""\nmsgstr[2] ""',
                           'msgstr[0] "%(num)s задача"\nmsgstr[1] "%(num)s задачи"\nmsgstr[2] "%(num)s задач"')):
        assert empty in text
        text = text.replace(empty, filled)
    russian.write_text(text, encoding="utf-8")
    code = tree / "cps/web.py"
    code.write_text(code.read_text().replace('lazy_gettext("Audio")', 'N_("Images")'))

    script().update(tree)

    assert script().words(read(russian.with_suffix(".mo"), read_mo)) == {
        "Videos": "Видео", ("%(num)s task", "%(num)s tasks"): ("%(num)s задача", "%(num)s задачи", "%(num)s задач")}
    assert "Audio" not in russian.read_text(encoding="utf-8")
    # a new word waits in the source file until somebody asks for it in Russian
    assert "Images" in read(tree / "cps/translations_iiab/messages.pot")
    assert "Images" not in read(russian)

    before = state(tree)
    script().update(tree)
    assert state(tree) == before


def fill_in(path, word, translation):
    text = path.read_text(encoding="utf-8")
    empty = f'msgid "{word}"\nmsgstr ""'
    assert empty in text
    path.write_text(text.replace(empty, f'msgid "{word}"\nmsgstr "{translation}"'), encoding="utf-8")


def test_the_script_refuses_a_language_that_calibre_web_does_not_have(tree):
    """A folder with an unknown name would stop every page."""
    with pytest.raises(SystemExit, match="creole"):
        script().update(tree, ["ru", "creole"])

    assert not (tree / "cps/translations_iiab").exists()


def test_the_script_leaves_out_a_translation_that_lost_its_placeholder(tree, capsys):
    page = tree / "cps/themes/standard/templates/page.html"
    page.write_text("{{ _('Up to %(size)s MB', size=5) }}")
    script().update(tree, ["ru"])
    assert "left out" not in capsys.readouterr().out
    russian = tree / "cps/translations_iiab/ru/LC_MESSAGES/messages.po"
    fill_in(russian, "Up to %(size)s MB", "До %(razmer)s МБ")

    script().update(tree)

    assert script().words(read(russian.with_suffix(".mo"), read_mo)) == {}
    assert "ru: left out" in capsys.readouterr().out
    assert "%(razmer)s" in russian.read_text(encoding="utf-8")


def test_a_word_stays_until_janeczku_has_translated_it(tree):
    script().update(tree, ["ru"])
    russian = tree / "cps/translations_iiab/ru/LC_MESSAGES/messages.po"
    fill_in(russian, "Videos", "Видео")
    with open(tree / "messages.pot", "a") as file:
        file.write('\nmsgid "Videos"\nmsgstr ""\n')

    script().update(tree)
    assert "Видео" in russian.read_text(encoding="utf-8")

    with open(tree / "cps/translations/ru/LC_MESSAGES/messages.po", "a", encoding="utf-8") as file:
        file.write('\nmsgid "Videos"\nmsgstr "Видеозаписи"\n')
    script().update(tree)
    # the pages read his .mo file, which doesn't have it yet
    assert "Видео" in russian.read_text(encoding="utf-8")

    compile_theirs(tree)
    script().update(tree)
    assert "Видео" not in russian.read_text(encoding="utf-8")


def show(translation, word, **values):
    """A page with this word, drawn as Calibre-Web draws it."""
    page = Environment(extensions=["jinja2.ext.i18n"])
    page.install_gettext_callables(lambda text: translation, lambda *text: translation, newstyle=True)
    return page.from_string("{{ _(word, **values) }}").render(word=word, values=values)


@pytest.mark.parametrize("word, translation, shown", [
    ("Up to %(size)s MB", "До %(size)s МБ", "До 5 МБ"),
    ("Up to %(size)s MB", "100 %% из %(size)s МБ", "100 % из 5 МБ"),
    ("Up to %(size)s MB", "%%(size)s, %(size)s", "%(size)s, 5"),
    ("Up to %(size)s MB", "%%(size)s%(", None),
    ("Up to %(size)s MB", "До %(size) МБ", None),
    ("Up to %(size)s MB", "До % (size)s МБ", None),
    ("Up to %(size)s MB", "До %(size)s МБ, 100%", None),
    ("Up to %(size)s MB", "До %(size)s МБ (100 %)", None),
    ("Watch", "100 % видео", None),
])
def test_the_script_leaves_out_a_translation_that_would_stop_its_page(tree, capsys, word, translation, shown):
    page = tree / "cps/themes/standard/templates/page.html"
    page.write_text("{{ _('Up to %(size)s MB', size=5) }}{{ _('Watch') }}")
    script().update(tree, ["ru"])
    russian = tree / "cps/translations_iiab/ru/LC_MESSAGES/messages.po"
    fill_in(russian, word, translation)
    capsys.readouterr()

    script().update(tree)

    compiled = script().words(read(russian.with_suffix(".mo"), read_mo))
    if shown:
        assert (compiled, show(translation, word, size=5)) == ({word: translation}, shown)
    else:
        assert (compiled, "ru: left out" in capsys.readouterr().out) == ({}, True)
        with pytest.raises((ValueError, TypeError)):
            show(translation, word, size=5)
    assert translation in russian.read_text(encoding="utf-8")


def test_a_percent_sign_stays_plain_where_the_english_word_has_a_plain_one(tree):
    """The code shows such a word as it is, without values to fill in."""
    (tree / "cps/web.py").write_text('_("100% yours")')
    script().update(tree, ["ru"])
    russian = tree / "cps/translations_iiab/ru/LC_MESSAGES/messages.po"
    fill_in(russian, "100% yours", "100 % ваше")

    script().update(tree)

    assert script().words(read(russian.with_suffix(".mo"), read_mo)) == {"100% yours": "100 % ваше"}


def test_the_script_stops_at_a_template_it_cannot_read(tree):
    script().update(tree, ["ru"])
    before = state(tree / "cps/translations_iiab")
    (tree / "cps/themes/standard/templates/page.html").write_text("{{ _('Watch') }}\n{% if %}")

    with pytest.raises(SystemExit, match="templates/page.html, line 2"):
        script().update(tree, ["ru"])

    assert state(tree / "cps/translations_iiab") == before


def test_a_word_that_gains_or_loses_its_plural_is_listed_again(tree):
    script().update(tree, ["ru"])
    russian = tree / "cps/translations_iiab/ru/LC_MESSAGES/messages.po"
    fill_in(russian, "Videos", "Видео")
    code = tree / "cps/web.py"
    code.write_text('_("Books"); ngettext("Videos", "%(num)s videos", 2); lazy_gettext("Audio"); _("%(num)s task")\n')

    script().update(tree, ["ru"])

    words = script().words(read(russian))
    assert words[("Videos", "%(num)s videos")] == ("", "", "")
    assert words["%(num)s task"] == ""
    assert "Videos" not in words and ("%(num)s task", "%(num)s tasks") not in words


def test_a_plural_of_a_word_that_janeczku_has_without_one_is_listed(tree):
    (tree / "cps/web.py").write_text('_("Videos"); ngettext("Books", "%(num)s books", 2)')

    script().update(tree)

    assert ("Books", "%(num)s books") in script().words(read(tree / "cps/translations_iiab/messages.pot"))
