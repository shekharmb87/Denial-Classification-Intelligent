"""The look-and-feel helpers: safe markup, no external resources, motion can be turned off."""
from __future__ import annotations

import re

import pytest

import theme
from denial_agent import config
from denial_agent.db import repository
from denial_agent.db.session import session_scope


def test_css_loads_nothing_from_outside():
    # no remote fonts, images, imports or scripts: works offline and leaks nothing
    assert not re.search(r"https?://|@import|url\(|<script|javascript:", theme.CSS, re.I)


def test_every_animation_is_disabled_for_reduced_motion():
    assert "@media (prefers-reduced-motion:reduce)" in theme.CSS
    reduced = theme.CSS.split("@media (prefers-reduced-motion:reduce)")[1]
    assert "animation:none !important" in reduced and "transition:none !important" in reduced


def test_css_defines_every_keyframe_it_uses():
    defined = set(re.findall(r"@keyframes (\w+)", theme.CSS))
    used = set(re.findall(r"animation:\s*(di\w+)", theme.CSS)) | set(re.findall(r",(di\w+) ", theme.CSS))
    assert used and used <= defined, used - defined


def test_css_braces_are_balanced():
    assert theme.CSS.count("{") == theme.CSS.count("}")


@pytest.mark.parametrize("name", list(theme._ICONS))
def test_icons_are_well_formed_svg(name):
    svg = theme.icon(name)
    assert svg.startswith("<svg") and svg.endswith("</svg>") and 'aria-hidden="true"' in svg
    assert svg.count("<svg") == svg.count("</svg>") == 1


def test_nav_icons_use_material_symbols():
    assert all(re.fullmatch(r":material/\w+:", v) for v in theme.NAV_ICONS.values())


def test_logo_escapes_provider_name_and_shortens_long_ones():
    hostile = '<script>alert(1)</script>&"\''
    svg = theme.logo_lockup_svg(hostile)
    assert "<script>" not in svg and "&lt;script&gt;" in svg
    long = theme.logo_lockup_svg("A" * 80)
    assert "A" * 31 not in long and "…" in long


def test_logo_svgs_are_xml_declared_images():
    for svg in (theme.logo_mark_svg(), theme.logo_lockup_svg("Riverside")):
        assert svg.startswith('<svg xmlns="http://www.w3.org/2000/svg"') and svg.strip().endswith("</svg>")


# ---- provider name rules --------------------------------------------------------------------
def test_provider_name_default_and_cleaning(db):
    with session_scope() as s:
        assert repository.get_provider_name(s) == config.DEFAULT_PROVIDER_NAME
    assert repository.clean_provider_name("  Riverside \t Medical   Group ") == "Riverside Medical Group"


@pytest.mark.parametrize("bad", ["", "   ", "x" * (config.MAX_PROVIDER_NAME_LEN + 1), "bad\x00name"])
def test_provider_name_rejects_bad_values(bad):
    with pytest.raises(ValueError):
        repository.clean_provider_name(bad)


def test_setting_round_trip_and_update(db):
    with session_scope() as s:
        repository.set_setting(s, "provider_name", "First", "alice")
    with session_scope() as s:
        repository.set_setting(s, "provider_name", "Second", "alice")
    with session_scope() as s:
        assert repository.get_provider_name(s) == "Second"
