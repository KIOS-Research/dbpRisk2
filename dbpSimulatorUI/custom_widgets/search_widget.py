import pandas as pd
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QStandardItem, QStandardItemModel
from qgis.PyQt.QtWidgets import QWidget, QHBoxLayout, QSizePolicy, QLineEdit, QPushButton, QCompleter
from qgis.core import QgsProject, QgsFeatureRequest

NODE_LAYER_KINDS = (("junctions", "junction"), ("reservoirs", "reservoir"), ("tanks", "tank"))
_KIND_ORDER = {"tank": 0, "reservoir": 1, "junction": 2}


def _role_value(role):
    for convert in (int, lambda r: int(r.value)):
        try:
            return convert(role)
        except (TypeError, ValueError, AttributeError):
            pass
    return 256


_ID_ROLE = _role_value(Qt.ItemDataRole.UserRole) + 1


class CompleterLineEdit(QLineEdit):
    """
    Custom QLineEdit that shows completer popup on focus/click.
    """

    def __init__(self, *args, **kwargs):
        """Constructor"""
        super().__init__(*args, **kwargs)
        # Set white background
        # Styled by the plugin theme (rounded field with a magnifier)
        self.setObjectName("nodeSearchInput")

    def focusInEvent(self, event):
        """Handler for event if user starts interacting with keyboard"""
        super().focusInEvent(event)
        if self.completer() and self.text() == "":
            self.completer().complete()

    def mousePressEvent(self, event):
        """Handler for event if user clicked inside the widget"""
        super().mousePressEvent(event)
        if self.completer():
            self.completer().complete()

    def keyPressEvent(self, event):
        comp = self.completer()
        if comp and event.key() in (Qt.Key.Key_Down, Qt.Key.Key_Up):
            if not comp.popup().isVisible():
                comp.complete()  # open pop up completion
                return
        super().keyPressEvent(event)


class SearchWidget(QWidget):
    """
    Custom widget for searching features in QGIS.

    Attributes
    ----------
    canvas : QgsMapCanvas
        The map canvas of the QGIS project instance.
    layer : QgsVectorLayer
        Layer the widget listens to:
    df : pandas.DataFrame
        Dataframe containing all features of the layer.
    subset : pandas.DataFrame
        Dataframe containing a subset of df.
    completer : QCompleter
        Class that provides completions based on the subset dataframe.
    """

    def __init__(self, layer_name, canvas):
        super().__init__()
        self.canvas = canvas

        base_name = layer_name
        for suffix, _kind in NODE_LAYER_KINDS:
            if base_name.endswith(f"_{suffix}"):
                base_name = base_name[:-(len(suffix) + 1)]
                break

        project = QgsProject.instance()
        self.layers = []
        self.layer_kinds = {}  # layer id -> 'junction' / 'reservoir' / 'tank'

        for suffix, kind in NODE_LAYER_KINDS:
            found = project.mapLayersByName(f"{base_name}_{suffix}")
            if found:
                self.layers.append(found[0])
                self.layer_kinds[found[0].id()] = kind

        self.layer = self.layers[0] if self.layers else None

        self.df = None
        self.subset = None
        self.completer = None
        self._freeze_subset = False
        self._all_ids_set = set()

        self.setup_ui()
        self.connect_signals()
        self.load_layer_data()

    def connect_signals(self):
        for lyr in self.layers:
            lyr.selectionChanged.connect(self.change_subset)

        self.search_input.textChanged.connect(self.on_text_changed)
        self.search_input.returnPressed.connect(self._on_enter)

    def load_layer_data(self, dma=None):
        rows = []

        for lyr in self.layers:
            # skip layers that failed to load or have no "id" column
            if not lyr.isValid() or lyr.fields().indexOf("id") == -1:
                continue
            if dma is not None and lyr.fields().indexOf("DMA") != -1:
                request = QgsFeatureRequest().setFilterExpression(f'"DMA" = \'{dma}\'')
                features = list(lyr.getFeatures(request))
            else:
                features = list(lyr.getFeatures())

            kind = self.layer_kinds.get(lyr.id(), "junction")
            for feat in features:
                rows.append({
                    'id': str(feat['id']),
                    'fid': feat.id(),
                    'layer_id': lyr.id(),
                    'kind': kind
                })

        self.df = pd.DataFrame(rows, columns=['id', 'fid', 'layer_id', 'kind'])
        self.subset = self.df
        self._all_ids_set = set(self.df['id'].astype(str))
        self.update_completer()

    def update_completer(self):
        """Update the completer with current subset DataFrame data"""
        if hasattr(self, 'search_input'):
            rows = self.subset.assign(_order=self.subset['kind'].map(_KIND_ORDER).fillna(9))
            rows = rows.sort_values('_order', kind='stable')
            model = QStandardItemModel(self)
            for node_id, kind in zip(rows['id'].astype(str), rows['kind']):
                label = node_id if kind == "junction" else f"{node_id}  ({kind})"
                item = QStandardItem(label)
                item.setData(node_id, _ID_ROLE)
                item.setEditable(False)
                model.appendRow(item)
            self.completer = QCompleter(model, self)
            self.completer.setCompletionRole(_ID_ROLE)
            self.completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
            self.completer.setFilterMode(Qt.MatchFlag.MatchContains)
            self.completer.setMaxVisibleItems(4)
            self.completer.activated[str].connect(self._select_by_text)
            self.search_input.setCompleter(self.completer)

    def setup_ui(self):
        """Sets the UI of the widget"""
        layout = QHBoxLayout()

        # Search input with instant autocomplete
        self.search_input = CompleterLineEdit()
        self.search_input.setPlaceholderText("Enter node id...")

        # Fill the whole field so every click lands on the search box (and opens the list)
        self.search_input.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        # Install event filter to handle mouse clicks
        self.search_input.installEventFilter(self)

        # Selection tool button
        self.selection_tool_button = QPushButton()
        self.selection_tool_button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.selection_tool_button.setMaximumWidth(35)
        self.selection_tool_button.setMaximumHeight(35)
        self.selection_tool_button.setToolTip("Enable Selection Tool")

        # Set icon and styling for selection tool button
        from qgis.PyQt.QtGui import QIcon
        from qgis.core import QgsApplication



        self.selection_tool_button.setStyleSheet("""
            QPushButton {
                background-color: white;
                border: 2px solid #cccccc;
                border-radius: 10px;
                padding: 4px;
            }
            QPushButton:hover {
                background-color: #f0f0f0;
                border: 1px solid #0078d4;
            }
            QPushButton:pressed {
                background-color: #e0e0e0;
            }
        """)

        layout.addWidget(self.search_input)

        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.setLayout(layout)

    def change_subset(self):

        if self._freeze_subset:
            return

        selected_rows = []

        for lyr in self.layers:
            fids = list(lyr.selectedFeatureIds())
            if not fids:
                continue

            matches = (self.df['layer_id'] == lyr.id()) & (self.df['fid'].isin(fids))
            part = self.df[matches]
            if not part.empty:
                selected_rows.append(part)

        if not selected_rows:
            self.subset = self.df
            self.search_input.setText("")
            self.update_completer()
            return

        self.subset = pd.concat(selected_rows, ignore_index=True)

        # keep only first selected id in text box
        self.search_input.setText(str(self.subset.iloc[0]['id']))
        self.update_completer()

    def on_text_changed(self):
        text = self.search_input.text().strip()

        if text == "":
            selected_rows = []
            for lyr in self.layers:
                fids = list(lyr.selectedFeatureIds())
                if not fids:
                    continue
                matches = (self.df['layer_id'] == lyr.id()) & (self.df['fid'].isin(fids))
                selected_rows.append(self.df[matches])

            if selected_rows:
                self.subset = pd.concat(selected_rows, ignore_index=True)
            else:
                self.subset = self.df

            self.update_completer()

    def _select_by_text(self, text: str):
        text = text.strip()
        if not text:
            return

        matches = self.df[self.df['id'] == text]
        if matches.empty:
            return

        self._freeze_subset = True
        try:
            for lyr in self.layers:
                lyr.removeSelection()

            for _, row in matches.iterrows():
                layer_id = row['layer_id']
                fid = int(row['fid'])

                for lyr in self.layers:
                    if lyr.id() == layer_id:
                        lyr.select(fid)   # use select instead of selectByIds([fid])
                        break
        finally:
            self._freeze_subset = False

        self.canvas.refresh()

    def select_node(self):
        """Function to handle when pressing the select_button"""

        self._select_by_text(self.search_input.text())

    def _on_enter(self):
        text = self.search_input.text().strip()
        if not text:
            return

        comp = self.search_input.completer()
        # block temporary completer for not interfering
        if comp:
            comp.blockSignals(True)
        try:
            if text in self._all_ids_set:
                # Protection for not changing the subset from change_subset()
                self._freeze_subset = True
                try:
                    self._select_by_text(text)
                finally:
                    self._freeze_subset = False

        finally:
            if comp:
                comp.blockSignals(False)
                if comp.popup() and comp.popup().isVisible():
                    comp.popup().hide()
