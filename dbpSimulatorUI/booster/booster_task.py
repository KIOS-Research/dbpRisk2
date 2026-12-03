# -*- coding: utf-8 -*-
import logging
import os
import re
import time
import traceback

from qgis.core import Qgis, QgsMessageLog, QgsTask
from qgis.PyQt.QtCore import pyqtSignal

LOG_TAG = "dbpRisk boosters"

# Progress lines printed by chlorine_injection.py
_RE_PLACEMENT_H = re.compile(r"Injection node (\d+) of (\d+)")
_RE_PLACEMENT_M = re.compile(r"Solving for m = (\d+)")
_RE_SCHEDULE_H = re.compile(r"Booster (\d+)/(\d+), Step (\d+)/(\d+)")
_RE_MPC = re.compile(r"MPC window (\d+)-(\d+)")
_RE_CHECK = re.compile(r"Checking window (\d+)-(\d+)")
_RE_H_CACHED = re.compile(r"exists - loading the existing H matrix|Loaded existing H matrix")


class _Cancelled(Exception):
    pass


class BoosterOptimizationTask(QgsTask):
    """params: network, excel, work_dir, lower_bound, upper_bound, num_boosters,
    existing_ids, existing_sources, optimizer."""

    task_finished = pyqtSignal(object, object)   # (result dict | None, error text | None)
    status_changed = pyqtSignal(str)
    placement_done = pyqtSignal(object)
    bar_progress = pyqtSignal(int, int)

    STEPS = 2

    def __init__(self, params):
        super().__init__("dbpRisk: chlorine booster optimisation", QgsTask.Flag.CanCancel)
        self.params = params
        self.result = None
        self.error = None
        self.log_path = os.path.join(params["work_dir"], "booster_optimisation.log")
        self._log = None
        self._phase = "setup"
        self._started = time.time()
        self._step = (0, "Preparing")
        self._step_started = self._started
        self._last_status = ("", 0.0)
        self._ts_total = max(1, int(params.get("sim_days", 1) * 86400 / max(1, params.get("time_step", 300))))
        self._bars = [0, 0]
        self._window_step = max(1, int(int(12 * 3600 / max(1, params.get("time_step", 300))) / 3))
        self._windows = max(1, -(-self._ts_total // self._window_step))
        self._window_guess = 60.0
        self._sims = [0, 0, None]
        self._mpc = [0, None]

    def _bar(self, index, value):
        value = int(max(self._bars[index - 1], min(100, value)))
        if value != self._bars[index - 1]:
            self._bars[index - 1] = value
            self.bar_progress.emit(index, value)
            self.setProgress(0.1 * self._bars[0] + 0.9 * self._bars[1])

    def _cancellable(self, base):
        task = self

        def guard(name):
            original = getattr(base, name)

            def method(obj, *args, **kwargs):
                if task.isCanceled():
                    raise _Cancelled()
                return original(obj, *args, **kwargs)
            return method

        names = ("getComputedQualityTimeSeries", "getComputedHydraulicTimeSeries", "getComputedTimeSeries",
                 "solveCompleteHydraulics", "solveCompleteQuality", "runQualityAnalysis", "runHydraulicAnalysis")
        return type("CancellableEpanet", (base,), {n: guard(n) for n in names if hasattr(base, n)})

    @staticmethod
    def _minutes(seconds):
        if seconds < 60:
            return "less than a minute"
        return f"{seconds / 60:.0f} min"

    def _set_step(self, number, title, progress=None):
        self._step = (number, title)
        self._step_started = time.time()
        if progress is not None:
            self.setProgress(progress)
        self._status("", force=True)

    def _status(self, detail, fraction=None, force=False, left=None):
        number, title = self._step
        now = time.time()
        parts = [f"{number}) {title}" if number else title]
        if detail:
            parts.append(detail)
        parts.append(f"{self._minutes(now - self._started)} elapsed")
        in_step = now - self._step_started
        if left is None and fraction and fraction >= 0.01 and in_step >= 15:
            left = in_step * (1 - fraction) / fraction
        if left is not None and in_step >= 15:
            parts.append(f"about {self._minutes(left)} left" + (" in this stage" if number < self.STEPS else ""))
        text = " · ".join(parts)
        if force or (text != self._last_status[0] and now - self._last_status[1] >= 1.0):
            self._last_status = (text, now)
            self.status_changed.emit(text)

    def _schedule_progress(self, detail):
        now = time.time()
        spent = now - self._step_started
        done, total, sims_started = self._sims
        windows_done, mpc_started = self._mpc
        if mpc_started is None:
            rate = (now - sims_started) / done if done and sims_started else 0.0
            left = (total - done) * rate + self._windows * self._window_guess
        else:
            rate = (now - mpc_started) / windows_done if windows_done else self._window_guess
            left = (self._windows - windows_done) * rate
        fraction = spent / (spent + left) if spent + left > 0 else 0.0
        self._bar(2, 97 * fraction)
        self._status(detail, fraction, left=left)

    # -- output of the optimisation program -------------------------------
    def _print(self, *args, sep=" ", end="\n", file=None, flush=False):
        text = sep.join(str(a) for a in args)
        try:
            if self._log:
                self._log.write(text + end)
                self._log.flush()
        except Exception:
            logging.getLogger("dbpRisk").debug("Ignored error", exc_info=True)

        if self.isCanceled():
            raise _Cancelled()

        m = _RE_SCHEDULE_H.search(text)
        if m:
            b, nb, t, nt = (int(x) for x in m.groups())
            if self._sims[2] is None:
                self._sims[2] = time.time()
            self._sims[:2] = [(b - 1) * nt + t - 1, nb * nt]
            self._schedule_progress(f"water-quality simulation {(b - 1) * nt + t} of {nb * nt}")
        else:
            m = _RE_PLACEMENT_H.search(text)
            if m:
                i, n = (int(x) for x in m.groups())
                self._bar(1, 1 + 89 * i / max(1, n))
                self._status(f"candidate node {i} of {n}", i / max(1, n))
            elif _RE_PLACEMENT_M.search(text):
                k = int(_RE_PLACEMENT_M.search(text).group(1))
                self._bar(1, 90 + 10 * (k - 1) / max(1, self.params["num_boosters"]))
                self._status(f"best location{'s' if k > 1 else ''} for {k} booster{'s' if k > 1 else ''}")
            elif self._step[0] == 2 and _RE_H_CACHED.search(text):
                self._sims[0] = self._sims[1]
                self._status("reusing the water-quality simulations of an earlier run with the same settings",
                             force=True)
            elif _RE_MPC.search(text):
                k = int(_RE_MPC.search(text).group(1)) // self._window_step + 1
                if self._mpc[1] is None:
                    self._mpc[1] = time.time()
                self._mpc[0] = k - 1
                self._schedule_progress(f"optimising the schedules, time window {k} of {self._windows}")
            elif _RE_CHECK.search(text):
                k = int(_RE_CHECK.search(text).group(1)) // self._window_step + 1
                self._bar(2, 97 + 2 * k / self._windows)
                self._status(f"checking the schedules, time window {k} of {self._windows}")
            # the per-step lines above are too many for the QGIS log panel
            if text.strip():
                QgsMessageLog.logMessage(text, LOG_TAG, Qgis.MessageLevel.Info)

    # -- QgsTask ------------------------------------------------------------
    def run(self):
        from . import chlorine_injection as ci

        p = self.params
        started = time.time()
        self._started = started
        try:
            os.makedirs(p["work_dir"], exist_ok=True)
            self._log = open(self.log_path, "w", encoding="utf-8")
        except Exception:
            self._log = None

        ci.print = self._print          # route the program's print() to the log/progress
        original_epanet = ci.epanet
        ci.epanet = self._cancellable(original_epanet)
        timings = []
        try:
            self._bar(1, 1)
            self._status("loading the network and existing boosters", force=True)
            self._phase = "loading the network and existing boosters"
            inj = ci.Injection(
                network=p["network"],
                optimizer=p["optimizer"],
                SimDays=p["sim_days"],
                th=p["time_step"],
                tq=p["time_step"],
                tstep=p["time_step"],
                Ub=p["upper_bound"],
                Lb=p["lower_bound"],
                num_boosters=p["num_boosters"],
                already_existing_BS_ID=p["existing_ids"],
                already_existing_BS_SourceType=p["existing_sources"],
                existing_excel=p["excel"],
                work_dir=p["work_dir"],
            )

            self._phase = "booster placement"
            self._set_step(1, "Optimal Location")
            inj.booster_placement()
            timings.append(("Placement", time.time() - self._step_started))
            self._bar(1, 100)
            options = [list(x) for x in (inj.booster_station_list or [])]
            chosen = list(inj.selected_boosters or []) or (
                options[min(p["num_boosters"], len(options)) - 1] if options else [])
            self.placement_done.emit({
                "selected_boosters": chosen,
                "placement_options": options,
                "results_folder": str(inj.folder),
                "log": self.log_path,
                "seconds": time.time() - started,
                "simulations": len(chosen) * self._ts_total,
                "windows": self._windows,
                "sim_days": p.get("sim_days"),
            })

            self._phase = "booster scheduling"
            self._set_step(2, "Injection Scheduling")
            scheduling_started = time.time()
            inj.booster_scheduling()
            timings.append(("Scheduling", time.time() - scheduling_started))

            self._phase = "analysis of the schedules"
            self._bar(2, 99)
            self._status("checking the optimised schedules", force=True)
            analysis = inj.analyze_booster_simulation(
                booster_excel=inj._p("BoosterSchedules.xlsx"),
                existing_excel=p["excel"],
            )
            timings.append(("Analysis", time.time() - self._step_started))

            self.result = {
                "solver": "Gurobi" if inj.gurobi_bool else "HiGHS / OSQP",
                "selected_boosters": list(inj.selected_boosters or []),
                "placement_options": [list(x) for x in (inj.booster_station_list or [])],
                "threshold_nodes": (analysis or {}).get("threshold_nodes", {}),
                "results_folder": str(inj.folder),
                "schedules_excel": inj._p("BoosterSchedules.xlsx"),
                "log": self.log_path,
                "started": started,
                "seconds": time.time() - started,
                "timings": timings,
            }
            self._bar(2, 100)
            self.setProgress(100)
            return True
        except _Cancelled:
            return False
        except Exception:
            self.error = f"Failed during {self._phase}.\n\n{traceback.format_exc()}"
            try:
                if self._log:
                    self._log.write("\n" + self.error)
            except Exception:
                logging.getLogger("dbpRisk").debug("Ignored error", exc_info=True)
            return False
        finally:
            ci.epanet = original_epanet
            try:
                del ci.print            # back to the normal print()
            except Exception:
                logging.getLogger("dbpRisk").debug("Ignored error", exc_info=True)
            try:
                if self._log:
                    self._log.close()
            except Exception:
                logging.getLogger("dbpRisk").debug("Ignored error", exc_info=True)

    def finished(self, result):
        # runs on the main (GUI) thread
        if self.isCanceled() and not result:
            self.task_finished.emit(None, None)
        else:
            self.task_finished.emit(self.result if result else None, None if result else self.error)
