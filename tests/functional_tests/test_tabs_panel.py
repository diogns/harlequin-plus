from __future__ import annotations

from typing import Awaitable, Callable

import pytest

from harlequin import Harlequin
from harlequin.components.tabs_panel import BufferTab, RenameModal
from tests.functional_tests.helpers import wait_for_editor
from tests.waiting import wait_for


@pytest.mark.asyncio
async def test_tabs_can_be_renamed_closed_and_reopened(
    app: Harlequin,
    wait_for_workers: Callable[[Harlequin], Awaitable[None]],
) -> None:
    async with app.run_test(size=(140, 40)) as pilot:
        await wait_for_workers(app)
        editor = await wait_for_editor(pilot, app)
        tabs = app.editor_collection
        editor.text = "select 1"
        await pilot.press("ctrl+n")
        await wait_for(pilot, lambda: tabs.tab_count == 2, description="a second tab")
        editor.text = "select 2"

        # rename the active tab
        await pilot.press("alt+r")
        await wait_for(
            pilot, lambda: isinstance(app.screen, RenameModal), description="rename"
        )
        await pilot.press(*"consulta dos", "enter")
        await wait_for(
            pilot,
            lambda: tabs.buffer_states["tab-2"].name == "consulta dos",
            description="the tab to be renamed",
        )
        assert tabs.tabs.query_one("#tab-2", BufferTab).buffer_name == "consulta dos"

        # closing keeps the tab in the closed list, under its name
        await pilot.press("ctrl+w")
        await wait_for(pilot, lambda: tabs.tab_count == 1, description="tab closed")
        assert [c.name for c in tabs.closed_buffers] == ["consulta dos"]
        assert tabs.closed_buffers[0].text == "select 2"
        # with something closed, the tab row (and its menu button) stays visible
        assert not tabs.has_class("hide-tabs")

        # the x on the last tab closes it too, leaving an empty buffer
        tabs.post_message(BufferTab.CloseRequested("tab-1"))
        await wait_for(
            pilot, lambda: len(tabs.closed_buffers) == 2, description="x closed tab"
        )
        assert editor.text == ""
        assert [c.text for c in tabs.closed_buffers] == ["select 1", "select 2"]

        # the panel lists open and closed tabs
        await pilot.press("alt+t")
        await wait_for(
            pilot, lambda: tabs.tabs_panel.has_class("open"), description="panel"
        )
        option_list = tabs.tabs_panel.option_list
        prompts = [
            str(option_list.get_option_at_index(i).prompt)
            for i in range(option_list.option_count)
        ]
        assert any("consulta dos" in prompt for prompt in prompts)
        assert any("CLOSED (2)" in prompt for prompt in prompts)

        # ctrl+t reopens the most recently closed tab, with its text and name
        await pilot.press("escape")
        await pilot.press("ctrl+t")
        await wait_for(pilot, lambda: tabs.tab_count == 2, description="reopened")
        await wait_for(pilot, lambda: editor.text == "select 1", description="text")
        assert [c.name for c in tabs.closed_buffers] == ["consulta dos"]

        # closed tabs are part of what the editor cache saves
        cache = app._build_editor_cache()
        assert cache is not None
        assert [c.name for c in cache.closed] == ["consulta dos"]
        assert [b.text for b in cache.buffers] == ["", "select 1"]
