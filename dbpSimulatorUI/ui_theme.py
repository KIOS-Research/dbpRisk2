# -*- coding: utf-8 -*-
import logging
import os

from qgis.PyQt.QtCore import QSize, Qt
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import (QAbstractButton, QAbstractItemView, QPushButton,
                                 QTableView, QToolButton)

ENABLED = True

_PLUGIN_DIR = os.path.dirname(__file__)
_ICON_DIR = os.path.join(_PLUGIN_DIR, 'images', 'theme')
_QSS_FILE = os.path.join(_PLUGIN_DIR, 'theme', 'style.qss')
_qss_cache = None

BUTTON_ICONS = {
    # data and models
    'loadmodels': 'layers',
    'data_manager': 'database',
    'load_sensor_data': 'download',
    'viewtimeseries': 'series',
    'viewtimeseries_1': 'series',
    'api_settings': 'api-key',
    # scenario builder
    'insert_action': 'plus',
    'import_scenario': 'import',
    'export_scenario': 'export',
    'delete_action': 'trash',
    'clear_scenario': 'clear',
    'run_simulation': 'play-white',
    # results
    'show_update_map': 'pin',
    'map_settings': 'settings',
    'plot': None,
    'storeexcel1': 'export',
    'export_results_button3': 'export',
    'calculate_m': 'calc-white',
    'booster_excel_clear': 'clear',
    'calculate_risk_h': 'calc-white',
    # plots panel and data manager
    'export_pdf': None,
    'btnOpen': 'folder',
    'btnDelete': 'trash',
}

BROWSE_BUTTONS = ('loadexcel', 'loadexcel_2', 'loadexcel_3', 'loadinp', 'booster_excel_browse')


def icon_path(name):
    """Absolute path of a theme icon ('info' -> .../images/theme/info.svg)."""
    return os.path.join(_ICON_DIR, name + '.svg')


def icon(name):
    path = icon_path(name)
    return QIcon(path) if os.path.exists(path) else QIcon()


def style_sheet():
    global _qss_cache
    if _qss_cache is None:
        try:
            with open(_QSS_FILE, 'r', encoding='utf-8') as f:
                qss = f.read()
            _qss_cache = qss.replace('@IMG@', _ICON_DIR.replace('\\', '/'))
        except Exception:
            _qss_cache = ''
    return _qss_cache


def toolbar_style_sheet():
    """Flat, browser-like look for the QGIS toolbar row (used in focus mode only)."""
    img = _ICON_DIR.replace('\\', '/')
    return f"""
QMainWindow#QgisApp {{
    background: #ffffff;
}}
QMainWindow#QgisApp > QToolBar {{
    background: #ffffff;
    border: none;
    border-bottom: 1px solid #e4e7ec;
    padding: 4px 8px;
    spacing: 4px;
}}
QMainWindow#QgisApp > QToolBar::separator {{
    background: #e4e7ec;
    width: 1px;
    margin: 6px 6px;
}}
QMainWindow#QgisApp > QToolBar QToolButton {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: 8px;
    padding: 5px;
    color: #1f2733;
}}
QMainWindow#QgisApp > QToolBar QToolButton:hover {{
    background: #eef2f7;
}}
QMainWindow#QgisApp > QToolBar QToolButton:pressed {{
    background: #dfe6f0;
}}
QMainWindow#QgisApp > QToolBar QToolButton:checked {{
    background: #e8f0fe;
    border-color: #c6dafc;
}}
QMainWindow#QgisApp > QToolBar QToolButton::menu-button {{
    border: none;
    width: 16px;
    border-top-right-radius: 8px;
    border-bottom-right-radius: 8px;
}}
QMainWindow#QgisApp > QToolBar QToolButton::menu-arrow {{
    image: url("{img}/chevron-down.svg");
    width: 10px;
    height: 10px;
}}
QMainWindow#QgisApp > QToolBar QToolButton#dbpHelpButton {{
    border: 1px solid #d0d5dd;
    border-radius: 15px;
    padding: 4px 24px 4px 10px;
}}
QMainWindow#QgisApp > QToolBar QToolButton#dbpHelpButton:hover {{
    background: #f0f5ff;
    border-color: #a8c7fa;
}}
QMainWindow#QgisApp > QToolBar QToolButton#dbpHelpButton::menu-button {{
    border: none;
    border-left: 1px solid #e4e7ec;
    width: 18px;
    border-top-right-radius: 15px;
    border-bottom-right-radius: 15px;
}}
"""


def apply_theme(widget):
    if not ENABLED or widget is None:
        return
    try:
        qss = style_sheet()
        if qss:
            widget.setStyleSheet(qss)
    except Exception:
        logging.getLogger("dbpRisk").debug("Ignored error", exc_info=True)


def decorate_buttons(root):
    if not ENABLED or root is None:
        return
    try:
        for name, icon_name in BUTTON_ICONS.items():
            if not icon_name:
                continue
            button = root.findChild(QAbstractButton, name)
            if button is not None:
                button.setIcon(icon(icon_name))
                button.setIconSize(QSize(16, 16))

        for name in BROWSE_BUTTONS:
            button = root.findChild(QToolButton, name)
            if button is not None:
                button.setIcon(icon('folder'))
                button.setIconSize(QSize(16, 16))
                button.setText('')
                button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
                if not button.toolTip():
                    button.setToolTip('Browse…')
    except Exception:
        logging.getLogger("dbpRisk").debug("Ignored error", exc_info=True)


def smooth_scrolling(root):
    if not ENABLED or root is None:
        return
    try:
        for view in root.findChildren(QTableView):
            view.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
            view.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
            view.setAlternatingRowColors(True)
    except Exception:
        logging.getLogger("dbpRisk").debug("Ignored error", exc_info=True)


def pointer_cursors(root):
    if not ENABLED or root is None:
        return
    try:
        for cls in (QPushButton, QToolButton):
            for button in root.findChildren(cls):
                button.setCursor(Qt.CursorShape.PointingHandCursor)
    except Exception:
        logging.getLogger("dbpRisk").debug("Ignored error", exc_info=True)


def polish(widget):
    apply_theme(widget)
    decorate_buttons(widget)
    smooth_scrolling(widget)
    pointer_cursors(widget)
