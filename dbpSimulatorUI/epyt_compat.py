import logging
import os
import shutil
import tempfile
import time

_LOG = logging.getLogger("dbpRisk")
_PREFIX = "dbprisk_epanet_"
_installed = False


def _new_workdir():
    return tempfile.mkdtemp(prefix=_PREFIX)


def _cleanup_old_workdirs(max_age_hours=12):
    """Remove private folders left behind by an earlier QGIS session."""
    root = tempfile.gettempdir()
    now = time.time()
    try:
        for name in os.listdir(root):
            if name.startswith(_PREFIX):
                path = os.path.join(root, name)
                try:
                    if now - os.path.getmtime(path) > max_age_hours * 3600:
                        shutil.rmtree(path, ignore_errors=True)
                except OSError:
                    _LOG.debug("Could not remove %s", path, exc_info=True)
    except OSError:
        _LOG.debug("Could not list %s", root, exc_info=True)


def install():
    """Patch epyt.epanet once (safe to call several times)."""
    global _installed
    if _installed:
        return
    try:
        from epyt import epanet as _epanet_cls
    except Exception:
        return

    original_init = _epanet_cls.__init__
    original_unload = _epanet_cls.unload
    original_load_msx = _epanet_cls.loadMSXFile

    def __init__(self, *argv, **kwargs):
        # Only the normal "open this .inp file" call is redirected
        if (len(argv) == 1 and isinstance(argv[0], (str, os.PathLike))
                and str(argv[0]).lower().endswith(".inp") and os.path.isfile(argv[0])):
            workdir = _new_workdir()
            private_inp = os.path.join(workdir, os.path.basename(str(argv[0])))
            shutil.copyfile(str(argv[0]), private_inp)
            self._dbp_workdir = workdir
            self._dbp_original_inp = str(argv[0])
            argv = (private_inp,)
        original_init(self, *argv, **kwargs)

    def loadMSXFile(self, msxname, *args, **kwargs):
        if isinstance(msxname, (str, os.PathLike)) and os.path.isfile(msxname):
            workdir = getattr(self, "_dbp_workdir", None)
            if not workdir:
                workdir = _new_workdir()
                self._dbp_workdir = workdir
            private_msx = os.path.join(workdir, os.path.basename(str(msxname)))
            if os.path.abspath(private_msx) != os.path.abspath(str(msxname)):
                shutil.copyfile(str(msxname), private_msx)
            msxname = private_msx
        return original_load_msx(self, msxname, *args, **kwargs)

    def runEPANETexe(self):
        """Never start the EPANET executable from QGIS.

        The original writes '@#xxxx.txt/.bin' into the *current* folder, which
        inside QGIS is its install folder (C:\\Program Files\\QGIS ...) and not
        writable, and it starts an external process. Returning [False, '', '']
        makes EPyT (getComputedTimeSeries) use its own library-based method instead.
        """
        return [False, "", ""]

    def unload(self, *args, **kwargs):
        try:
            return original_unload(self, *args, **kwargs)
        finally:
            workdir = getattr(self, "_dbp_workdir", None)
            if workdir:
                shutil.rmtree(workdir, ignore_errors=True)
                self._dbp_workdir = None

    _epanet_cls.__init__ = __init__
    _epanet_cls.loadMSXFile = loadMSXFile
    _epanet_cls.unload = unload
    _epanet_cls.runEPANETexe = runEPANETexe
    _installed = True
    _cleanup_old_workdirs()
