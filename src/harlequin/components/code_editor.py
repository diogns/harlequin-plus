from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import List, Union

from sqlfmt.api import Mode, format_string
from sqlfmt.exception import SqlfmtError
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.geometry import Offset
from textual.message import Message
from textual.reactive import reactive
from textual.timer import Timer
from textual.widgets import Button, Tabs, TextArea
from textual.widgets.text_area import EditHistory, Location, Selection
from textual.worker import Worker, WorkerState
from textual_textarea import TextAreaSaved, TextEditor

from harlequin.autocomplete import (
    NO_SYMBOLS,
    BufferSymbols,
    MemberCompleter,
    WordCompleter,
    find_symbols,
)
from harlequin.components.confirm_modal import ConfirmModal
from harlequin.components.tabs_panel import BufferTab, RenameModal, TabsPanel
from harlequin.components.text_modal import ErrorModal
from harlequin.editor_cache import (
    MAX_CLOSED_BUFFERS,
    BufferState,
    ClosedBuffer,
    adopt_recovery,
    closed_buffers,
    load_cache,
)
from harlequin.exception import HarlequinExternalError
from harlequin.external import launch_external_editor
from harlequin.messages import WidgetMounted
from harlequin.statements import find_separators

SYMBOL_SCAN_INTERVAL = 0.3
"""Seconds an edit waits before the buffer is re-read for symbols."""


@dataclass
class EditorState:
    """One buffer's state; the active buffer's lives in the editor, the rest here."""

    text: str = ""
    name: str = ""
    selection: Selection = field(default_factory=Selection)
    scroll_offset: Offset = field(default_factory=Offset)
    undo_history: Union[EditHistory, None] = None


def _blank_history(template: EditHistory) -> EditHistory:
    """Returns an empty undo history, configured like the template."""
    return EditHistory(
        max_checkpoints=template.max_checkpoints,
        checkpoint_timer=template.checkpoint_timer,
        checkpoint_max_characters=template.checkpoint_max_characters,
    )


class CodeEditor(TextEditor, inherit_bindings=False):
    class Submitted(Message, bubble=True):
        """Posted when user runs the query.

        Attributes:
            lines: The lines of code being submitted.
            cursor: The position of the cursor
        """

        def __init__(self, text: str) -> None:
            super().__init__()
            self.text = text

    class SymbolsFound(Message):
        """Posted when the loaded buffer's identifiers have been re-read."""

        def __init__(self, symbols: BufferSymbols) -> None:
            super().__init__()
            self.symbols = symbols

    _symbol_scan_timer: Union[Timer, None] = None
    _symbol_scan_failed: bool = False
    """Whether the last symbol scan failed; one toast per failure streak."""

    @on(TextArea.Changed)
    def schedule_symbol_scan(self, message: TextArea.Changed) -> None:
        """Re-read the buffer's symbols, at most once per scan interval."""
        if self._symbol_scan_timer is None:
            self._symbol_scan_timer = self.set_timer(
                SYMBOL_SCAN_INTERVAL, self._scan_for_symbols
            )

    def _scan_for_symbols(self) -> None:
        self._symbol_scan_timer = None
        self.read_symbols(self.text)

    @work(
        thread=True,
        exclusive=True,
        exit_on_error=False,
        group="symbol_scanners",
    )
    def read_symbols(self, text: str) -> None:
        self.post_message(self.SymbolsFound(symbols=find_symbols(text)))

    @on(Worker.StateChanged)
    def handle_symbol_scan_error(self, message: Worker.StateChanged) -> None:
        if (
            message.state == WorkerState.ERROR
            and message.worker.name == "read_symbols"
            and message.worker.error is not None
            and not self._symbol_scan_failed
        ):
            # a scan failure is a degraded buffer, not a reason to die; typing
            # in the same broken buffer would toast on every debounced scan.
            self._symbol_scan_failed = True
            self.app.notify(
                "Harlequin could not read this buffer's identifiers.",
                severity="warning",
            )

    @on(SymbolsFound)
    def reset_symbol_scan_failure(self, message: SymbolsFound) -> None:
        # not stopped: SymbolsFound must keep bubbling to the app.
        self._symbol_scan_failed = False

    def selected_queries(self) -> list[str]:
        """
        Returns the list of queries that intersect
        with the current selection.
        """
        if self.text_input is None or not self.text.strip():
            return []

        if ";" not in self.text:
            return [self.text]

        separators = find_separators(self.text)
        if not separators:
            # a semicolon could be in a string literal,
            # so there may not be query separators even if
            # there are literal semicolons in the text.
            return [self.text]

        # a selection can be made in either direction, so its end
        # can come before its start.
        selection_start = min(self.selection.start, self.selection.end)
        selection_end = max(self.selection.start, self.selection.end)

        # each query spans from the end of the previous separator
        # (or the start of the buffer) through its own separator.
        queries: list[tuple[Location, Location, str]] = []
        query_start: Location = (0, 0)
        for query_end in [*separators, self.text_input.document.end]:
            q = self.text_input.get_text_range(start=query_start, end=query_end).strip()
            if q:
                queries.append((query_start, query_end, q))
            query_start = query_end

        if not queries:
            return []

        # an empty selection (a bare cursor) spans no range, so it only
        # overlaps a query if it sits strictly inside that query.
        overlapping = [
            q
            for start, end, q in queries
            if start < selection_end and end > selection_start
        ]
        if overlapping:
            return overlapping

        # the cursor sits on a boundary between queries (or in the whitespace
        # between them); run the first query that ends at or after the cursor.
        for _, end, q in queries:
            if end >= selection_start:
                return [q]

        # the cursor is in trailing whitespace after the last query.
        return [queries[-1][2]]

    def capture_state(self) -> Union[EditorState, None]:
        """
        Returns the state of the buffer loaded in the editor, or None if the
        editor has not yet composed its TextArea.
        """
        if self.text_input is None:
            return None
        return EditorState(
            text=self.text_input.text,
            selection=self.text_input.selection,
            scroll_offset=self.text_input.scroll_offset,
            undo_history=self.text_input.history,
        )

    def load_state(self, state: EditorState) -> None:
        """Swaps a buffer's state into the editor, in place of what it holds now."""
        if self.text_input is None:
            return
        # load_text clears the history it finds, so hand it a throwaway one and
        # install the buffer's own history afterwards.
        self.text_input.history = _blank_history(self.text_input.history)
        self.text_input.load_text(state.text)
        self.text_input.history = state.undo_history or _blank_history(
            self.text_input.history
        )
        self.text_input.selection = state.selection
        self.text_input.scroll_to(*state.scroll_offset, animate=False)

    def on_mount(self) -> None:
        self.post_message(EditorCollection.EditorSwitched(active_editor=self))
        self.post_message(WidgetMounted(widget=self))
        if self.text_input is not None:
            self.post_message(WidgetMounted(widget=self.text_input))
        self.has_shown_clipboard_error = False

    def on_unmount(self) -> None:
        self.post_message(EditorCollection.EditorSwitched(active_editor=None))

    def on_text_area_saved(self, message: TextAreaSaved) -> None:
        self.app.notify(f"Editor contents saved to {message.path}")
        if hasattr(self.app, "data_catalog"):
            self.app.data_catalog.update_file_tree()

    def on_text_area_clipboard_error(self) -> None:
        if not self.has_shown_clipboard_error:
            self.app.notify(
                "Could not access system clipboard.\n"
                "See https://harlequin.sh/docs/troubleshooting/copying-and-pasting",
                severity="error",
                timeout=10,
            )
            self.has_shown_clipboard_error = True

    async def action_submit(self) -> None:
        self.post_message(self.Submitted(self.text))

    def action_format(self) -> None:
        if self.text_input is None:
            return
        old_selection = self.text_input.selection
        old_text = self.text

        try:
            formatted_text = format_string(old_text, Mode())
        except SqlfmtError as e:
            self.app.push_screen(
                ErrorModal(
                    title="Formatting Error",
                    header="There was an error while formatting your file:",
                    error=e,
                )
            )
        else:
            if formatted_text != old_text:
                self.text = formatted_text
                self.text_input.selection = old_selection
                self.app.notify("Formatted query.")
            else:
                self.app.notify("Query was already formatted; no changes made.")

    def action_launch_external_editor(self) -> None:
        """Round-trips the buffer through the user's editor.

        Synchronous on the main thread, because the app has to be suspended for
        the editor to own the terminal; the result is assigned to `text`, which
        checkpoints undo history, so the whole round trip is one Ctrl+Z away.
        """
        if self.text_input is None:
            return
        old_selection = self.text_input.selection
        try:
            edit = launch_external_editor(self.app, self.text)
        except HarlequinExternalError as e:
            self.app.push_screen(
                ErrorModal(
                    title="External Editor Error",
                    header=e.title,
                    error=e,
                )
            )
            return
        if edit.text is None:
            self.app.notify(
                f"Your editor exited with status {edit.returncode}; "
                "no changes were made to the buffer.",
                severity="warning",
            )
        elif edit.text != self.text:
            self.text = edit.text
            # assigning text moves the cursor to the start of the document, and
            # a shorter buffer may no longer hold the position it was at.
            self.text_input.selection = Selection(
                self.text_input.clamp_visitable(old_selection.start),
                self.text_input.clamp_visitable(old_selection.end),
            )

    def action_focus_results_viewer(self) -> None:
        if hasattr(self.app, "action_focus_results_viewer"):
            self.app.action_focus_results_viewer()

    def action_focus_data_catalog(self) -> None:
        if hasattr(self.app, "action_focus_data_catalog"):
            self.app.action_focus_data_catalog()


class EditorCollection(Vertical):
    """
    A row of tabs over a single editor. Switching tabs swaps the loaded buffer's
    state out of the editor and the newly-active buffer's state in.
    """

    BORDER_TITLE = "Query Editor"
    theme: reactive[str] = reactive("harlequin")

    class EditorSwitched(Message):
        def __init__(self, active_editor: Union[CodeEditor, None]) -> None:
            self.active_editor = active_editor
            super().__init__()

    def __init__(
        self,
        name: Union[str, None] = None,
        id: Union[str, None] = None,  # noqa: A002
        classes: Union[str, None] = None,
        disabled: bool = False,
        language: str = "sql",
        theme: str = "harlequin",
    ):
        super().__init__(
            name=name,
            id=id,
            classes=classes,
            disabled=disabled,
        )
        self.language = language
        self.counter = 0
        self._word_completer: WordCompleter | None = None
        self._member_completer: MemberCompleter | None = None
        self._buffer_symbols: BufferSymbols = NO_SYMBOLS
        self.startup_cache = load_cache()
        self.recovered_cache, self.recovered_from = adopt_recovery()
        self.buffer_states: dict[str, EditorState] = {}
        self.loaded_buffer_id: str | None = None
        self.closed_buffers: list[ClosedBuffer] = closed_buffers(
            self.recovered_cache or self.startup_cache
        )
        self.tabs = Tabs()
        self.tabs.can_focus = False
        self.menu_button = Button("☰", id="tabs_menu_button", compact=True)
        self.menu_button.can_focus = False
        self.menu_button.tooltip = "All tabs of this session (alt+t)"
        self.tabs_panel = TabsPanel(id="tabs_panel")
        self.editor = CodeEditor(id="buffer", language=language, theme=theme)
        self.theme = theme

    def compose(self) -> ComposeResult:
        with Horizontal(id="tab_row"):
            yield self.tabs
            yield self.menu_button
        with Horizontal(id="editor_body"):
            yield self.editor
            yield self.tabs_panel

    @property
    def current_editor(self) -> CodeEditor:
        return self.editor

    @property
    def active(self) -> Union[str, None]:
        """The ID of the active buffer's tab."""
        return self.tabs.active or None

    @property
    def tab_count(self) -> int:
        return len(self.buffer_states)

    @property
    def buffers(self) -> List[BufferState]:
        """The state of every buffer, in tab order, for the editor cache."""
        self._save_loaded_buffer()
        return [
            BufferState(selection=state.selection, text=state.text, name=state.name)
            for state in self.buffer_states.values()
        ]

    @property
    def active_buffer_index(self) -> int:
        buffer_ids = list(self.buffer_states)
        if self.loaded_buffer_id is None or self.loaded_buffer_id not in buffer_ids:
            return 0
        return buffer_ids.index(self.loaded_buffer_id)

    @property
    def member_completer(self) -> MemberCompleter | None:
        return self._member_completer

    @member_completer.setter
    def member_completer(self, new_completer: MemberCompleter) -> None:
        self._member_completer = new_completer
        new_completer.update_buffer_symbols(self._buffer_symbols)
        self.editor.member_completer = new_completer

    @property
    def word_completer(self) -> WordCompleter | None:
        return self._word_completer

    @word_completer.setter
    def word_completer(self, new_completer: WordCompleter) -> None:
        self._word_completer = new_completer
        new_completer.update_buffer_symbols(self._buffer_symbols)
        self.editor.word_completer = new_completer

    @on(CodeEditor.SymbolsFound)
    def update_completer_symbols(self, message: CodeEditor.SymbolsFound) -> None:
        """Hand the loaded buffer's symbols to the completers.

        They are kept here as well, since the app swaps in whole new completers
        every time it rebuilds them from the catalog. The message goes on to the
        app, which asks the Data Catalog to load the items the buffer names.
        """
        self._buffer_symbols = message.symbols
        for completer in (self._word_completer, self._member_completer):
            if completer is not None:
                completer.update_buffer_symbols(message.symbols)

    async def on_mount(self) -> None:
        # a recovered session started from the cache, so it is strictly newer
        cache = self.recovered_cache or self.startup_cache
        if cache is not None and cache.buffers:
            for buffer in cache.buffers:
                await self.action_new_buffer(state=buffer, activate=False)
            self._activate_cached_buffer(cache.focus_index)
        else:
            await self.action_new_buffer()
        if self.recovered_cache is not None:
            self.notify(
                "Recovered buffers from a session that ended unexpectedly.",
                title="Buffers recovered",
            )
        self.editor.theme = self.theme
        self.editor.word_completer = self.word_completer
        self.editor.member_completer = self.member_completer
        self.remove_class("premount")
        self._sync_tabs()
        self.post_message(WidgetMounted(widget=self))

    def on_focus(self) -> None:
        self.editor.focus()

    def on_tabs_tab_activated(self, message: Tabs.TabActivated) -> None:
        message.stop()
        new_buffer_id = message.tab.id
        if new_buffer_id is None or new_buffer_id == self.loaded_buffer_id:
            return
        self._save_loaded_buffer()
        self.loaded_buffer_id = new_buffer_id
        state = self.buffer_states.get(new_buffer_id)
        if state is not None:
            self.editor.load_state(state)
        self.post_message(self.EditorSwitched(active_editor=self.editor))
        self._sync_tabs()
        self.editor.focus()

    def watch_theme(self, theme: str) -> None:
        if self.editor.is_mounted:
            self.editor.theme = theme

    async def insert_buffer_with_text(self, query_text: str) -> None:
        state = BufferState(selection=Selection(), text=query_text)
        await self.action_new_buffer(state=state)

    async def action_new_buffer(
        self, state: Union[BufferState, None] = None, activate: bool = True
    ) -> CodeEditor:
        if self._closing or self._pruning:
            # a collection on its way out mounts nothing, and `Tabs` raises
            # when it activates a tab that never reached the DOM.
            return self.editor
        self.counter += 1
        new_buffer_id = f"tab-{self.counter}"
        buffer_name = getattr(state, "name", None) or f"Tab {self.counter}"
        self.buffer_states[new_buffer_id] = (
            EditorState(text=state.text, selection=state.selection, name=buffer_name)
            if state is not None
            else EditorState(name=buffer_name)
        )
        await self.tabs.add_tab(BufferTab(buffer_name, id=new_buffer_id))
        if activate:
            # adding the first tab activates it; any later tab has to be
            # activated here to swap its state into the editor.
            self.tabs.active = new_buffer_id
            self.editor.focus()
        self._sync_tabs()
        return self.editor

    def action_close_buffer(self) -> None:
        if self.active is not None:
            self.close_buffer(self.active)

    def close_buffer(self, buffer_id: str) -> None:
        """Closes a tab, keeping its text in the closed list if it had any."""
        self._save_loaded_buffer()
        state = self.buffer_states.get(buffer_id)
        if state is not None:
            self._remember_closed(state)
        if self.tab_count > 1:
            if buffer_id == self.loaded_buffer_id:
                # the editor holds the closed buffer, so it is not saved back
                # when the next tab is activated.
                self.loaded_buffer_id = None
            self.buffer_states.pop(buffer_id, None)
            self.tabs.remove_tab(buffer_id)
        elif state is not None:
            self.counter += 1
            fresh = EditorState(name=f"Tab {self.counter}")
            self.buffer_states[buffer_id] = fresh
            self.editor.load_state(fresh)
            self._tab(buffer_id).rename(fresh.name)
        self._sync_tabs()
        self.editor.focus()

    def _remember_closed(self, state: EditorState) -> None:
        if not state.text.strip():
            return
        self.closed_buffers.insert(
            0, ClosedBuffer(name=state.name, text=state.text, closed_at=time.time())
        )
        del self.closed_buffers[MAX_CLOSED_BUFFERS:]

    async def reopen_closed_buffer(self, index: int) -> None:
        if not 0 <= index < len(self.closed_buffers):
            return
        closed = self.closed_buffers.pop(index)
        await self.action_new_buffer(
            state=BufferState(selection=Selection(), text=closed.text, name=closed.name)
        )

    async def action_reopen_closed_buffer(self) -> None:
        """Reopens the most recently closed tab."""
        await self.reopen_closed_buffer(0)

    def action_rename_buffer(self) -> None:
        if self.active is not None:
            self.rename_buffer(self.active)

    def rename_buffer(self, buffer_id: str) -> None:
        state = self.buffer_states.get(buffer_id)
        if state is None:
            return

        def apply(new_name: str | None) -> None:
            if new_name and buffer_id in self.buffer_states:
                self.buffer_states[buffer_id].name = new_name
                self._tab(buffer_id).rename(new_name)
                self._sync_tabs()

        self.app.push_screen(RenameModal(state.name), callback=apply)

    def rename_closed_buffer(self, index: int) -> None:
        if not 0 <= index < len(self.closed_buffers):
            return
        closed = self.closed_buffers[index]

        def apply(new_name: str | None) -> None:
            if new_name:
                closed.name = new_name
                self._sync_tabs()

        self.app.push_screen(RenameModal(closed.name), callback=apply)

    def action_toggle_tabs_panel(self) -> None:
        if self.tabs_panel.has_class("open"):
            self.tabs_panel.remove_class("open")
            self.editor.focus()
        else:
            self.tabs_panel.add_class("open")
            self._sync_tabs()
            self.tabs_panel.option_list.focus()

    def _tab(self, buffer_id: str) -> BufferTab:
        return self.tabs.query_one(f"#{buffer_id}", BufferTab)

    def _sync_tabs(self) -> None:
        """Shows the tab row when there is more than one tab or anything closed,
        and refreshes the tabs panel."""
        self.set_class(self.tab_count < 2 and not self.closed_buffers, "hide-tabs")
        if not self.tabs_panel.is_mounted:
            return
        active = self.active
        self.tabs_panel.update_items(
            [
                (buffer_id, state.name, buffer_id == active)
                for buffer_id, state in self.buffer_states.items()
            ],
            self.closed_buffers,
        )

    @on(BufferTab.CloseRequested)
    def close_clicked_tab(self, event: BufferTab.CloseRequested) -> None:
        event.stop()
        self.close_buffer(event.buffer_id)

    @on(BufferTab.RenameRequested)
    def rename_clicked_tab(self, event: BufferTab.RenameRequested) -> None:
        event.stop()
        self.rename_buffer(event.buffer_id)

    @on(Button.Pressed, "#tabs_menu_button")
    def menu_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.action_toggle_tabs_panel()

    @on(TabsPanel.Activate)
    async def panel_activate(self, event: TabsPanel.Activate) -> None:
        event.stop()
        if event.buffer_id is not None:
            self.tabs.active = event.buffer_id
        elif event.closed_index is not None:
            await self.reopen_closed_buffer(event.closed_index)

    @on(TabsPanel.Rename)
    def panel_rename(self, event: TabsPanel.Rename) -> None:
        event.stop()
        if event.buffer_id is not None:
            self.rename_buffer(event.buffer_id)
        elif event.closed_index is not None:
            self.rename_closed_buffer(event.closed_index)

    @on(TabsPanel.Forget)
    def panel_forget(self, event: TabsPanel.Forget) -> None:
        event.stop()
        if 0 <= event.closed_index < len(self.closed_buffers):
            del self.closed_buffers[event.closed_index]
            self._sync_tabs()

    @on(TabsPanel.ClosePanel)
    def panel_closed(self, event: TabsPanel.ClosePanel) -> None:
        event.stop()
        self.action_toggle_tabs_panel()

    async def action_close_all_buffers(self) -> None:
        """Close every buffer, leaving one empty one; confirms if any hold text."""
        if not any(buffer.text.strip() for buffer in self.buffers):
            await self._close_all_buffers()
            return

        async def close_if_confirmed(confirmed: bool | None) -> None:
            if confirmed:
                await self._close_all_buffers()

        if self.tab_count > 1:
            prompt = (
                f"Close all {self.tab_count} buffers? "
                "You can reopen them from the tabs panel (alt+t)."
            )
            confirm_label = "Close All"
        else:
            prompt = "Close this buffer? You can reopen it from the tabs panel (alt+t)."
            confirm_label = "Close"
        self.app.push_screen(
            ConfirmModal(
                prompt=prompt, confirm_label=confirm_label, cancel_label="Cancel"
            ),
            callback=close_if_confirmed,
        )

    async def _close_all_buffers(self) -> None:
        self._save_loaded_buffer()
        for state in reversed(list(self.buffer_states.values())):
            self._remember_closed(state)
        kept_buffer_id = self.active
        for buffer_id in list(self.buffer_states):
            if buffer_id != kept_buffer_id:
                # a second close-all can be part way through the same loop
                if self.buffer_states.pop(buffer_id, None) is not None:
                    await self.tabs.remove_tab(buffer_id)
        if kept_buffer_id is not None and kept_buffer_id in self.buffer_states:
            self.counter += 1
            fresh = EditorState(name=f"Tab {self.counter}")
            self.buffer_states[kept_buffer_id] = fresh
            self.editor.load_state(fresh)
            self._tab(kept_buffer_id).rename(fresh.name)
        self._sync_tabs()
        self.editor.focus()

    def action_next_buffer(self) -> None:
        if self.tab_count < 2:
            return
        self.tabs.action_next_tab()

    def _activate_cached_buffer(self, focus_index: int) -> None:
        """Reopens the buffer that was active when the cache was written."""
        buffer_ids = list(self.buffer_states)
        if not buffer_ids:
            # a collection on its way out opened none of them
            return
        if not 0 <= focus_index < len(buffer_ids):
            focus_index = 0
        self.tabs.active = buffer_ids[focus_index]

    def _save_loaded_buffer(self) -> None:
        """Copies the editor's contents back into the buffer they were loaded from."""
        if self.loaded_buffer_id is None:
            return
        state = self.editor.capture_state()
        if state is not None and self.loaded_buffer_id in self.buffer_states:
            state.name = self.buffer_states[self.loaded_buffer_id].name
            self.buffer_states[self.loaded_buffer_id] = state
