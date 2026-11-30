from __future__ import annotations

import time
from typing import TYPE_CHECKING, Sequence

from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.content import Content
from textual.message import Message
from textual.widgets import Button, Input, OptionList, Static, Tab
from textual.widgets.option_list import Option

from harlequin.components.modal import HarlequinModal

if TYPE_CHECKING:
    from harlequin.editor_cache import ClosedBuffer

CLOSE_GLYPH = "×"


class BufferTab(Tab):
    """An editor tab with a close button; double-click it to rename."""

    class CloseRequested(Message):
        def __init__(self, buffer_id: str) -> None:
            super().__init__()
            self.buffer_id = buffer_id

    class RenameRequested(Message):
        def __init__(self, buffer_id: str) -> None:
            super().__init__()
            self.buffer_id = buffer_id

    def __init__(self, buffer_name: str, id: str) -> None:  # noqa: A002
        self.buffer_name = buffer_name
        super().__init__(self._label_for(buffer_name), id=id)

    @staticmethod
    def _label_for(buffer_name: str) -> Content:
        return Content(f"{buffer_name} ").append(Content.styled(CLOSE_GLYPH, "dim"))

    def rename(self, buffer_name: str) -> None:
        self.buffer_name = buffer_name
        self.label = self._label_for(buffer_name)

    async def _on_click(self, event: events.Click) -> None:  # type: ignore[override]
        assert self.id is not None
        # the close glyph is the last cell before the tab's right padding
        if event.x >= self.size.width - 3:
            event.stop()
            self.post_message(self.CloseRequested(self.id))
        elif event.chain == 2:
            event.stop()
            self.post_message(self.RenameRequested(self.id))
        else:
            self.post_message(self.Clicked(self))


class RenameModal(HarlequinModal[str | None]):
    """Asks for a tab's new name."""

    BINDINGS = [Binding("escape", "cancel", show=False)]

    def __init__(self, current_name: str) -> None:
        super().__init__()
        self.current_name = current_name

    def compose(self) -> ComposeResult:
        with Vertical(id="modal_outer"):
            yield Input(value=self.current_name, id="rename_input")
            yield Static("Enter to rename · Esc to cancel", id="modal_footer")

    def on_mount(self) -> None:
        self.query_one("#modal_outer").border_title = "Rename tab"
        name_input = self.query_one(Input)
        name_input.focus()
        name_input.select_all()

    @on(Input.Submitted)
    def submit(self, event: Input.Submitted) -> None:
        event.stop()
        self.dismiss(event.value.strip() or None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class TabsPanel(Vertical):
    """Every tab of this session: the open ones and the ones closed earlier."""

    BINDINGS = [
        Binding("escape", "close_panel", "Close", show=False),
        Binding("r,alt+r", "rename", "Rename", show=False),
        Binding("delete,d", "forget", "Forget", show=False),
    ]

    class Activate(Message):
        """Show an open tab (`buffer_id`) or reopen a closed one (`closed_index`)."""

        def __init__(self, buffer_id: str | None, closed_index: int | None) -> None:
            super().__init__()
            self.buffer_id = buffer_id
            self.closed_index = closed_index

    class Rename(Message):
        def __init__(self, buffer_id: str | None, closed_index: int | None) -> None:
            super().__init__()
            self.buffer_id = buffer_id
            self.closed_index = closed_index

    class Forget(Message):
        def __init__(self, closed_index: int) -> None:
            super().__init__()
            self.closed_index = closed_index

    class ClosePanel(Message):
        pass

    def compose(self) -> ComposeResult:
        yield Static("Tabs", id="tabs_panel_title")
        yield OptionList(id="tabs_panel_list")
        with Horizontal(id="tabs_panel_buttons"):
            yield Button("Rename", id="tabs_panel_rename", compact=True)
            yield Button("Forget", id="tabs_panel_forget", compact=True)
        yield Static(
            "Enter: open · r: rename · d: forget closed · Esc: hide",
            id="tabs_panel_hint",
        )

    @property
    def option_list(self) -> OptionList:
        return self.query_one("#tabs_panel_list", OptionList)

    def update_items(
        self,
        open_tabs: Sequence[tuple[str, str, bool]],
        closed: Sequence[ClosedBuffer],
    ) -> None:
        """open_tabs are (buffer_id, name, is_active), in tab order."""
        option_list = self.option_list
        highlighted = option_list.highlighted_option
        previous_id = highlighted.id if highlighted is not None else None
        options: list[Option] = [Option(Text("OPEN", style="bold dim"), disabled=True)]
        for buffer_id, name, is_active in open_tabs:
            prompt = Text(
                "● " if is_active else "  ", style="bold" if is_active else ""
            )
            prompt.append(name, style="bold" if is_active else "")
            options.append(Option(prompt, id=f"open:{buffer_id}"))
        options.append(
            Option(Text(f"CLOSED ({len(closed)})", style="bold dim"), disabled=True)
        )
        if not closed:
            options.append(
                Option(Text("  nothing closed yet", style="dim"), disabled=True)
            )
        for index, closed_buffer in enumerate(closed):
            prompt = Text("  " + closed_buffer.name)
            closed_at = time.strftime(
                "%d %b %H:%M", time.localtime(closed_buffer.closed_at)
            )
            prompt.append(f"  {closed_at}", style="dim")
            first_line = next(
                (
                    line.strip()
                    for line in closed_buffer.text.splitlines()
                    if line.strip()
                ),
                "",
            )
            if first_line:
                prompt.append(f"\n    {first_line[:60]}", style="dim italic")
            options.append(Option(prompt, id=f"closed:{index}"))
        option_list.clear_options()
        option_list.add_options(options)
        ids = [option.id for option in options]
        if previous_id in ids:
            option_list.highlighted = ids.index(previous_id)
        else:
            option_list.highlighted = next(
                (i for i, option in enumerate(options) if not option.disabled), None
            )

    def _selection(self) -> tuple[str | None, int | None]:
        option = self.option_list.highlighted_option
        if option is None or option.id is None:
            return None, None
        kind, _, value = option.id.partition(":")
        if kind == "open":
            return value, None
        return None, int(value)

    @on(OptionList.OptionSelected, "#tabs_panel_list")
    def activate(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        buffer_id, closed_index = self._selection()
        self.post_message(self.Activate(buffer_id, closed_index))

    def action_rename(self) -> None:
        buffer_id, closed_index = self._selection()
        if buffer_id is not None or closed_index is not None:
            self.post_message(self.Rename(buffer_id, closed_index))

    def action_forget(self) -> None:
        _, closed_index = self._selection()
        if closed_index is not None:
            self.post_message(self.Forget(closed_index))

    def action_close_panel(self) -> None:
        self.post_message(self.ClosePanel())

    @on(Button.Pressed, "#tabs_panel_rename")
    def rename_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.action_rename()

    @on(Button.Pressed, "#tabs_panel_forget")
    def forget_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.action_forget()
