"""Virtual Qt table model backed by an LRU PageCache of plain Python lists.

Designed for 1M-10M+ rows at 60 FPS:
- `data()` performs ZERO disk I/O and ZERO PyArrow/Rust FFI calls.
- Cache hits resolve in < 1 µs from `OrderedDict[int, dict[str, list[Any]]]`.
- Cache misses return `""` immediately and schedule a debounced LIFO background fetch
  (target page + adjacent page), emitting `dataChanged` upon completion.
"""

from __future__ import annotations

from collections import OrderedDict
from typing import Any

from PySide6.QtCore import (
    QAbstractTableModel,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    Qt,
    Signal,
)
from PySide6.QtGui import QFont

from csv_editor.engine.csv_engine import CsvEngine
from csv_editor.engine.types import PAGE_SIZE, TableSnapshot, excel_col_name
from csv_editor.ui.workers import DebouncedPageFetcher

MAX_CACHED_PAGES: int = 8


class VirtualCsvTableModel(QAbstractTableModel):
    """High-performance virtual QAbstractTableModel with 8-page LRU cache."""

    snapshot_changed = Signal(object)

    def __init__(
        self,
        engine: CsvEngine,
        parent: QObject | None = None,
        page_size: int = PAGE_SIZE,
        max_cached_pages: int = MAX_CACHED_PAGES,
        debounce_ms: int = 15,
    ) -> None:
        super().__init__(parent)
        self._engine = engine
        self._page_size = page_size
        self._max_cached_pages = max(1, max_cached_pages)

        self._snapshot: TableSnapshot | None = None
        self._row_count: int = 0
        self._col_count: int = 0
        self._max_page: int = -1
        self._col_ids: tuple[str, ...] = ()
        self._header_labels: tuple[str, ...] = ()
        self._filtered_col_ids: frozenset[str] = frozenset()
        self._sort_directions: dict[str, bool] = {}

        self._generation: int = 0
        self._page_cache: OrderedDict[int, dict[str, list[Any]]] = OrderedDict()

        self._fetcher = DebouncedPageFetcher(
            engine=engine,
            page_size=page_size,
            debounce_ms=debounce_ms,
            parent=self,
        )
        self._fetcher.page_loaded.connect(self._on_page_loaded)

    @property
    def engine(self) -> CsvEngine:
        return self._engine

    @property
    def snapshot(self) -> TableSnapshot | None:
        return self._snapshot

    def col_id_at(self, col_idx: int) -> str | None:
        """Return the stable `col_id` for visual column index `col_idx`, or None."""
        if 0 <= col_idx < self._col_count:
            return self._col_ids[col_idx]
        return None

    @property
    def cached_page_indices(self) -> list[int]:
        """Return currently cached page indices in LRU -> MRU order."""
        return list(self._page_cache.keys())

    @property
    def max_cached_pages(self) -> int:
        return self._max_cached_pages

    def set_max_cached_pages(self, max_pages: int) -> None:
        """Dynamically adjust the PageCache capacity (e.g. 8 in Eco, 64 in Auto/Turbo >= 2 GB)."""
        self._max_cached_pages = max(1, int(max_pages))
        while len(self._page_cache) > self._max_cached_pages:
            self._page_cache.popitem(last=False)

    @staticmethod
    def _build_header_labels(snapshot: TableSnapshot) -> tuple[str, ...]:
        filtered_ids = {f.col_id for f in snapshot.active_filters}
        sort_dirs = {s.col_id: s.descending for s in snapshot.active_sorts}
        labels: list[str] = []
        for idx, col in enumerate(snapshot.columns):
            base = f"{excel_col_name(idx)}: {col.name}"
            suffix_parts: list[str] = []
            if col.col_id in sort_dirs:
                suffix_parts.append("▼" if sort_dirs[col.col_id] else "▲")
            if col.col_id in filtered_ids:
                suffix_parts.append("⏷")
            if suffix_parts:
                base = f"{base} {' '.join(suffix_parts)}"
            labels.append(base)
        return tuple(labels)

    def is_column_filtered(self, col_idx: int) -> bool:
        if 0 <= col_idx < self._col_count:
            return self._col_ids[col_idx] in self._filtered_col_ids
        return False

    def set_snapshot(self, snapshot: TableSnapshot | None) -> None:
        """Reset the model to display `snapshot` and clear the LRU page cache."""
        self.beginResetModel()
        self._generation += 1
        self._fetcher.set_generation(self._generation)
        self._page_cache.clear()
        self._snapshot = snapshot

        if snapshot is None:
            self._row_count = 0
            self._col_count = 0
            self._max_page = -1
            self._col_ids = ()
            self._header_labels = ()
            self._filtered_col_ids = frozenset()
            self._sort_directions = {}
        else:
            self._row_count = snapshot.visible_rows
            self._col_count = len(snapshot.columns)
            self._max_page = (
                (self._row_count - 1) // self._page_size if self._row_count > 0 else -1
            )
            self._col_ids = tuple(col.col_id for col in snapshot.columns)
            self._filtered_col_ids = frozenset(f.col_id for f in snapshot.active_filters)
            self._sort_directions = {s.col_id: s.descending for s in snapshot.active_sorts}
            self._header_labels = self._build_header_labels(snapshot)

        self.endResetModel()
        self.snapshot_changed.emit(snapshot)

        # Kick off an immediate fetch of page 0 so the initial viewport populates right away
        if self._row_count > 0 and self._col_count > 0:
            self._fetcher.request_page(0, self._generation, self._max_page, set())

    def apply_snapshot(self, snapshot: TableSnapshot | None) -> None:
        """Update the model to `snapshot`, preserving selection when structure is unchanged."""
        if snapshot is None or self._snapshot is None:
            self.set_snapshot(snapshot)
            return

        new_col_ids = tuple(col.col_id for col in snapshot.columns)
        if (
            snapshot.visible_rows != self._row_count
            or len(snapshot.columns) != self._col_count
            or new_col_ids != self._col_ids
        ):
            self.set_snapshot(snapshot)
            return

        new_filtered = frozenset(f.col_id for f in snapshot.active_filters)
        new_sorts = {s.col_id: s.descending for s in snapshot.active_sorts}
        new_headers = self._build_header_labels(snapshot)
        headers_changed = (
            new_headers != self._header_labels
            or new_filtered != self._filtered_col_ids
            or new_sorts != self._sort_directions
        )
        self._snapshot = snapshot
        self._filtered_col_ids = new_filtered
        self._sort_directions = new_sorts
        self._header_labels = new_headers

        if headers_changed and self._col_count > 0:
            self.headerDataChanged.emit(
                Qt.Orientation.Horizontal,
                0,
                self._col_count - 1,
            )

        self.invalidate_cache()
        self.snapshot_changed.emit(snapshot)

    def invalidate_cache(self) -> None:
        """Clear cached pages without resetting the entire model structure."""
        self._generation += 1
        self._fetcher.set_generation(self._generation)
        self._page_cache.clear()
        if self._row_count > 0 and self._col_count > 0:
            self.dataChanged.emit(
                self.index(0, 0),
                self.index(self._row_count - 1, self._col_count - 1),
                [Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole],
            )
            self._fetcher.request_page(0, self._generation, self._max_page, set())

    def rowCount(
        self,
        parent: QModelIndex | QPersistentModelIndex = QModelIndex(),  # noqa: B008
    ) -> int:
        if parent.isValid():
            return 0
        return self._row_count

    def columnCount(
        self,
        parent: QModelIndex | QPersistentModelIndex = QModelIndex(),  # noqa: B008
    ) -> int:
        if parent.isValid():
            return 0
        return self._col_count

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> Any:
        if role == Qt.ItemDataRole.FontRole and orientation == Qt.Orientation.Horizontal:
            if 0 <= section < self._col_count and self._col_ids[section] in self._filtered_col_ids:
                font = QFont()
                font.setBold(True)
                return font
            return None
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal:
            if 0 <= section < self._col_count:
                return self._header_labels[section]
            return None
        if 0 <= section < self._row_count:
            return str(section + 1)
        return None

    def flags(
        self,
        index: QModelIndex | QPersistentModelIndex,
    ) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        return (
            Qt.ItemFlag.ItemIsEnabled
            | Qt.ItemFlag.ItemIsSelectable
            | Qt.ItemFlag.ItemIsEditable
        )

    def data(
        self,
        index: QModelIndex | QPersistentModelIndex,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> Any:
        if (
            role not in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole)
            or not index.isValid()
        ):
            return None

        row = index.row()
        col = index.column()
        if row < 0 or row >= self._row_count or col < 0 or col >= self._col_count:
            return None

        col_id = self._col_ids[col]
        if role == Qt.ItemDataRole.EditRole:
            formula = self._engine.get_cell_formula(row, col_id)
            if formula is not None:
                return formula

        page_idx = row // self._page_size
        page = self._page_cache.get(page_idx)
        if page is not None:
            self._page_cache.move_to_end(page_idx)
            col_vals = page.get(col_id)
            if col_vals is None:
                return ""
            local_row = row - page_idx * self._page_size
            if local_row >= len(col_vals):
                return ""
            val = col_vals[local_row]
            if val is None:
                return ""
            return val if isinstance(val, str) else str(val)

        # On EditRole (user explicitly opened an editor via F2/double-click on an uncached row),
        # fetch just that single cell so the editor shows the real value rather than "".
        if role == Qt.ItemDataRole.EditRole:
            single = self._engine.fetch_page(row, 1, [col_id])
            vals = single.get(col_id)
            if vals:
                val = vals[0]
                return "" if val is None else (val if isinstance(val, str) else str(val))
            return ""

        # DisplayRole cache miss: never block UI thread; request debounced LIFO background fetch
        self._fetcher.request_page(
            page_idx,
            self._generation,
            self._max_page,
            set(self._page_cache.keys()),
        )
        return ""

    def setData(
        self,
        index: QModelIndex | QPersistentModelIndex,
        value: Any,
        role: int = Qt.ItemDataRole.EditRole,
    ) -> bool:
        if role != Qt.ItemDataRole.EditRole or not index.isValid() or self._snapshot is None:
            return False

        row = index.row()
        col = index.column()
        if row < 0 or row >= self._row_count or col < 0 or col >= self._col_count:
            return False

        col_id = self._col_ids[col]
        new_snap = self._engine.set_cells([(row, col_id, value)])
        self._snapshot = new_snap

        if isinstance(value, str) and value.startswith("="):
            fetched = self._engine.fetch_page(row, 1, [col_id]).get(col_id)
            display_val = fetched[0] if fetched else value
        else:
            display_val = value

        # Patch the cached page in-place so the edited cell updates immediately with zero flicker
        page_idx = row // self._page_size
        page = self._page_cache.get(page_idx)
        if page is not None:
            col_vals = page.get(col_id)
            local_row = row - page_idx * self._page_size
            if col_vals is not None and 0 <= local_row < len(col_vals):
                col_vals[local_row] = display_val

        self.dataChanged.emit(
            index,
            index,
            [Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole],
        )
        self.snapshot_changed.emit(new_snap)
        return True

    def _store_page(self, page_idx: int, page_data: dict[str, list[Any]]) -> None:
        self._page_cache[page_idx] = page_data
        self._page_cache.move_to_end(page_idx)
        while len(self._page_cache) > self._max_cached_pages:
            self._page_cache.popitem(last=False)

    def _on_page_loaded(self, generation: int, page_idx: int, page_data: object) -> None:
        if generation != self._generation or not isinstance(page_data, dict):
            return
        self._store_page(page_idx, page_data)

        top_row = page_idx * self._page_size
        if top_row >= self._row_count or self._col_count <= 0:
            return
        bottom_row = min(self._row_count - 1, top_row + self._page_size - 1)
        self.dataChanged.emit(
            self.index(top_row, 0),
            self.index(bottom_row, self._col_count - 1),
            [Qt.ItemDataRole.DisplayRole],
        )
