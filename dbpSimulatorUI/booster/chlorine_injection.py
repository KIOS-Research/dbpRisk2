# Chlorine booster placement & scheduling (dbpRisk 2.0, "Mitigation Strategies" tab).
#
# Adapted to run inside the QGIS plugin; the optimisation itself is unchanged:
#   - every file the program reads/writes lives in `work_dir` (QGIS's current folder
#     is not writable and is shared with other plugins),
#   - the existing-boosters Excel file is passed in (`existing_excel`),
#   - the interactive "Load existing H? Y/N" prompt answers Y automatically
#     (there is no console inside QGIS),
#   - Gurobi is used only when gurobipy is installed, and its licence is looked for
#     in the usual places instead of scanning the whole C: drive.

# Imported Packeges
import logging
from epyt import epanet
import matplotlib.pyplot as plt
import os
import numpy as np
import time
from scipy import sparse
try:
    import h5py
except Exception:
    h5py = None
from pathlib import Path
from matplotlib.lines import Line2D
from dataclasses import dataclass
import osqp
import scipy.sparse as sp
import pandas as pd
import re
from datetime import datetime
from pathlib import Path

class _NpzWriter:
    """Minimal stand-in for h5py.File(path, "w") that writes a compressed .npz."""

    def __init__(self, path):
        self.path = path
        self.arrays = {}

    def create_dataset(self, name, data=None, **kwargs):
        self.arrays[name] = data

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            np.savez_compressed(self.path, **self.arrays)
        return False


def _open_h_cache(path, mode):
    """Open the H-matrix cache: HDF5 when h5py is available, otherwise .npz."""
    if h5py is not None and str(path).endswith(".h5"):
        return h5py.File(path, mode)
    return np.load(path) if mode == "r" else _NpzWriter(path)


@dataclass
class BoosterStation:
    id: str
    source_type: str
    idx: int | None = None
    pattern_name: str | None = None
    series: np.ndarray | None = None



def _find_gurobi_licenses():
    """gurobi.lic files in the usual locations (scanning all of C:\\ took minutes)."""
    candidates = []
    env = os.environ.get("GRB_LICENSE_FILE")
    if env:
        candidates.append(Path(env))
    home = Path.home()
    candidates += [home / "gurobi.lic", home / "gurobi" / "gurobi.lic"]
    roots = [Path("C:/"), Path("C:/Program Files"), Path("/opt"), Path("/Library")]
    for root in roots:
        try:
            for folder in root.glob("gurobi*"):
                candidates += list(folder.rglob("gurobi.lic"))
        except Exception:
            logging.getLogger("dbpRisk").debug("Ignored error", exc_info=True)
    seen, found = set(), []
    for c in candidates:
        try:
            if c.is_file() and str(c) not in seen:
                seen.add(str(c))
                found.append(c)
        except Exception:
            logging.getLogger("dbpRisk").debug("Ignored error", exc_info=True)
    return found


def gurobi_implementation(gurobi_environ_lic=None):

    # Gurobi is optional: without gurobipy the HiGHS / OSQP solvers are used
    import importlib.util
    if importlib.util.find_spec("gurobipy") is None:
        print("gurobipy is not installed - using HiGHS/OSQP.")
        return False, None

    # If a license path is manually provided
    if gurobi_environ_lic is not None:
        lic_path = Path(gurobi_environ_lic)

        if lic_path.exists():
            os.environ["GRB_LICENSE_FILE"] = str(lic_path)
            print(f"Using provided Gurobi license: {lic_path}")
            return True, str(lic_path)

        return False, None


    # Search for all gurobi.lic files
    licenses = _find_gurobi_licenses()

    if not licenses:
        print("No Gurobi licenses found.")
        return False, None


    print("Found licenses:")
    for lic in licenses:
        print(f" - {lic}")


    best_license = None
    latest_expiration = datetime.min


    for lic in licenses:

        try:
            text = lic.read_text(errors="ignore")

            # Find expiration date
            # Supports:
            # EXPIRATION=2026-04-25
            # EXPIRATION 2026-04-25
            match = re.search(
                r"EXPIRATION\s*=?\s*(\d{4}-\d{2}-\d{2})",
                text,
                re.IGNORECASE
            )

            if match:

                exp_date = datetime.strptime(
                    match.group(1),
                    "%Y-%m-%d"
                )

                print(f"{lic} -> expires {exp_date.date()}")

                if exp_date > latest_expiration:
                    latest_expiration = exp_date
                    best_license = lic

            else:
                print(f"No expiration date found in: {lic}")


        except Exception as e:
            print(f"Error reading {lic}: {e}")


    if best_license is None:
        print("No valid Gurobi license found.")
        return False, None


    best_license = str(best_license)

    # Force Gurobi to use this license
    os.environ["GRB_LICENSE_FILE"] = best_license


    print("\nSelected Gurobi license:")
    print(best_license)
    print("Expiration:", latest_expiration.date())


    return True, best_license


def PercentageOutOfBounds(lb, ub, Matrix):

    # Count values < min_value or > max_value
    count = np.sum((Matrix < lb) | (Matrix > ub))

    Ts, NumberOfSensorNodes = np.shape(Matrix)

    count = 100 * count / (NumberOfSensorNodes * Ts)

    return count


def VolumeOutOfBounds(lb, ub, Matrix, demandsMatrix, timeStepInHours):
    # boolean mask of violations
    count = (Matrix < lb) | (Matrix > ub)

    vperc = (np.sum(count * demandsMatrix) / np.sum(demandsMatrix)) * 100

    return vperc


def RelaxedOutOfBoundsScore(lb, ub, Matrix):
    Matrix = np.asarray(Matrix)

    below_idx = Matrix < lb
    above_idx = Matrix > ub

    penalty_below = (Matrix[below_idx] - lb) ** 2
    penalty_above = (Matrix[above_idx] - ub) ** 2

    total_penalty = np.sum(penalty_below) + np.sum(penalty_above)

    T, N = Matrix.shape
    bound_range = ub - lb

    max_penalty = T * N * (bound_range ** 2)

    score = 100 * total_penalty / max_penalty

    return score



class Injection():

    optimizers = ["Gurobi", "Highs"]
    optimizer = "Highs"
    gurobi_environ_lic = None
    gurobi_bool = False
    network = "CY-DBP_v1.inp"
    dispname = None
    num_boosters = 3
    booster_station_list = []       # List of lists
    selected_boosters = []
    SimDays = 2
    th = 300
    tq = 300
    tstep = 300
    bulk = -1.5
    wallReactionCoeff = -0.5
    Ub = 0.5
    Lb = 0.1
    ref_val = 0.3
    already_existing_BS = []

    # extra_chlorination5

    def __init__(self, network="CY-DBP_v1.inp", optimizer="Gurobi", gurobi_environ_lic=None, 
                 SimDays=8, th=300, tq=300, tstep=300, bulk=-1.5, wallReactionCoeff=-0.5, 
                 Ub=0.6, Lb=0.3, ref_val=0.3, 
                 num_boosters=3, 
                 already_existing_BS_ID=["WTP", "Area_1", "Area_3"], 
                 already_existing_BS_SourceType=["CONCEN", "MASS", "MASS", "MASS"], cluster_start="dist", cluster_use=True,
                 existing_excel="existingBS.xlsx", work_dir=None, existing_excel_name=None):
        # Folder for every file this program reads/writes (caches, patterns, results)
        self.work_dir = Path(work_dir).resolve() if work_dir else Path.cwd()
        self.work_dir.mkdir(parents=True, exist_ok=True)

        # Set Gurobi optimizer
        if optimizer == "Gurobi":
            self.gurobi_bool, self.gurobi_environ_lic = gurobi_implementation(gurobi_environ_lic)
            if self.gurobi_bool:
                self.optimizer = "Gurobi"

        # Set Network
        self.network = network
        self.dispname = Path(network).stem
        self.SimDays = SimDays
        self.th = th
        self.tq = tq
        self.tstep = tstep
        self.bulk = bulk
        self.wallReactionCoeff = wallReactionCoeff

        self.Ub = Ub
        self.Lb = Lb
        self.ref_val = ref_val

        self.num_boosters = num_boosters
        self.cluster_start = cluster_start
        self.cluster_use = cluster_use


        self.already_existing_BS_ID = already_existing_BS_ID
        self.already_existing_BS_SourceType = already_existing_BS_SourceType


        # Load EPANET network
        d = epanet(network)

        node_ids = d.getNodeNameID()
        d.unload()  # only needed for the node IDs; close it so it doesn't stay open all run


        # =====================================================
        # Load existing booster stations from Excel
        # =====================================================

        if existing_excel_name is not None:
            existing_excel = existing_excel_name

        self.already_existing_BS = []

        if existing_excel and os.path.isfile(existing_excel):

            existing_df = pd.read_excel(
                existing_excel
            )

            missing_cols = [c for c in ("time", "value", "sensorlocation", "source") if c not in existing_df.columns]
            if missing_cols:
                raise ValueError(
                    f"The booster Excel file is missing the column(s): {', '.join(missing_cols)}\n"
                    f"File: {existing_excel}\n"
                    f"Expected columns: time, value, parameter, sensorlocation, units, source"
                )


            # Convert values correctly (handles decimal comma)

            if existing_df["value"].dtype == object:

                existing_df["value"] = (
                    existing_df["value"]
                    .astype(str)
                    .str.replace(",", ".")
                    .astype(float)
                )

            else:

                existing_df["value"] = (
                    existing_df["value"]
                    .astype(float)
                )


            # IMPORTANT:
            # Do NOT sort by time.
            # Excel row order is the EPANET pattern order.


            for booster_id, group in existing_df.groupby(
                    "sensorlocation",
                    sort=False
            ):

                idx = next(
                    (i for i, name in enumerate(node_ids)
                     if name == booster_id),
                    None
                )
                if idx is None:
                    raise ValueError(
                        f"Booster '{booster_id}' from the Excel file is not a node of the network "
                        f"{Path(network).name}."
                    )


                source_type = (
                    group["source"]
                    .iloc[0]
                )


                series = (
                    group["value"]
                    .to_numpy()
                )


                pat_name = (
                    booster_id
                    +
                    ".pat"
                )


                self.already_existing_BS.append(
                    BoosterStation(
                        id=booster_id,
                        source_type=source_type,
                        idx=idx,
                        pattern_name=pat_name,
                        series=series
                    )
                )


                print(
                    f"Existing booster loaded: "
                    f"{booster_id}, "
                    f"{len(series)} values, "
                    f"source={source_type}"
                )

        else:

            print(
                "No existing booster Excel file provided or file not found. "
                "Continuing without existing booster stations."
            )

        

        # Create results folder if it doesn't exist
        folder = self.work_dir / "results"
        folder.mkdir(parents=True, exist_ok=True)

        self.folder = folder.resolve()  # Path object with absolute path



    def _p(self, name):
        """Absolute path of a working file inside work_dir."""
        return str(self.work_dir / name)

    def booster_placement(self):
        if self.gurobi_bool:
            self.booster_placement_gurobi(self.cluster_start, self.cluster_use)
        else:
            self.booster_placement_highs(self.cluster_start, self.cluster_use)



    def booster_scheduling(self):
        if self.gurobi_bool:
            self.booster_scheduling_gurobi(
                self.num_boosters, self.selected_boosters, self.already_existing_BS_ID, self.already_existing_BS_SourceType, self.cluster_start, self.cluster_use)
        else:
            self.booster_scheduling_osqp(self.num_boosters, self.selected_boosters, self.already_existing_BS_ID, self.already_existing_BS_SourceType, self.cluster_start, self.cluster_use)



    def booster_placement_gurobi_optimization(self, d, H, NJnodesInd):

        os.environ["GRB_LICENSE_FILE"] = self.gurobi_environ_lic

        import gurobipy as gp
        from gurobipy import GRB

        n, _ = H.shape
        print(f"H shape{H.shape}")

        r_set = 0.5

        # -------------------------
        # Weights W
        # -------------------------
        demands_all = np.array(d.getNodeBaseDemands()[1])
        demands_DMA = demands_all[NJnodesInd]
        W = np.clip(demands_DMA, 0, None)
        W = W / np.max(W) if np.max(W) > 0 else np.ones_like(W)

        # -------------------------
        # Node IDs
        # -------------------------
        allNodeNames = d.getNodeNameID()
        nodeIDs = [allNodeNames[i] for i in NJnodesInd]


        # -------------------------
        # Model
        # -------------------------
        # env = gp.Env(empty=True)
        # env.setParam("LICENSEFILE", self.gurobi_environ_lic)
        # env.start()

        # model = gp.Model("row_selection", env=env)

        model = gp.Model("row_selection")
        model.Params.OutputFlag = 0

        # Variables (STRICT ORDER)
        x = model.addVars(n, vtype=GRB.BINARY, name="x")
        a = model.addVars(n, lb=0, ub=1, vtype=GRB.CONTINUOUS, name="a")
        e = model.addVars(n, lb=0, vtype=GRB.CONTINUOUS, name="e")

        # Replace your current setObjective with this:
        alpha = 10.0
        model.setObjective(
            gp.quicksum(a[i] for i in range(n)) +
            alpha * gp.quicksum(W[i] * e[i] for i in range(n)),
            GRB.MINIMIZE
        )

        # model.setObjectiveN(
        #     gp.quicksum(W[i] * e[i] for i in range(n)),
        #     index=0,
        #     priority=1,
        #     weight=1.0
        # )

        # --------------------------------------------------
        # Constraint 1: sum(x) = m (RHS updated in loop)
        # --------------------------------------------------
        budget_constr = model.addConstr(
            gp.quicksum(x[i] for i in range(n)) == 0,
            name="budget"
        )

        # --------------------------------------------------
        # Constraint 2: a_i - x_i <= 0
        # --------------------------------------------------
        for i in range(n):
            model.addConstr(
                a[i] - x[i] <= 0,
                name=f"link_{i}"
            )

        # --------------------------------------------------
        # Constraint 3: column error constraints
        # --------------------------------------------------
        for j in range(n):

            model.addConstr(
                gp.quicksum(H[i, j] * a[i] for i in range(n)) - e[j] <= r_set,
                name=f"pos_{j}"
            )

            model.addConstr(
                -gp.quicksum(H[i, j] * a[i] for i in range(n)) - e[j] <= -r_set,
                name=f"neg_{j}"
            )

        model.update()

        print("Vars:", model.NumVars)
        print("Constrs:", model.NumConstrs)

        # -------------------------
        # Optimization over m
        # -------------------------
        max_m = self.num_boosters

        injection_cost = np.full(max_m, np.nan)
        weighted_error = np.full(max_m, np.nan)

        sel_nodes = [None] * max_m
        sel_a = [None] * max_m

        for k in range(max_m):

            m_val = k + 1

            # IMPORTANT: do NOT copy model (keeps determinism closer to MATLAB)
            budget_constr.RHS = m_val

            model.optimize()

            if model.Status != GRB.OPTIMAL:
                raise RuntimeError(f"Gurobi failed for m={m_val}, status={model.Status}")

            # -------------------------
            # STRICT variable extraction (MATLAB-consistent)
            # -------------------------
            x_sol = np.array([x[i].X for i in range(n)]) > 0.5
            a_sol = np.array([a[i].X for i in range(n)])
            e_sol = np.array([e[i].X for i in range(n)])

            sel_a[k] = a_sol[a_sol > 0]

            injection_cost[k] = np.sum(a_sol) * 10000
            weighted_error[k] = np.dot(W, e_sol)

            sel_nodes[k] = [nodeIDs[i] for i in range(n) if x_sol[i]]

            print(f"Selected nodes for m={m_val}: {', '.join(sel_nodes[k])}")
        return injection_cost, weighted_error, sel_nodes

  
    def booster_placement_highs_optimization(self, d, H, NJnodesInd):
        import cvxpy as cp
        ###########################################
        # Part 2: Weighted row-selection optimization
        # CVXPY + HiGHS version
        ###########################################
        n, _ = H.shape
        print(f"H shape {H.shape}")

        r_set = 0.5

        # -------------------------
        # Weights W
        # -------------------------
        demands_all = np.array(d.getNodeBaseDemands()[1])
        demands_DMA = demands_all[NJnodesInd]
        W = np.clip(demands_DMA, 0, None)
        W = W / np.max(W) if np.max(W) > 0 else np.ones_like(W)

        # -------------------------
        # Node IDs
        # -------------------------
        allNodeNames = d.getNodeNameID()
        nodeIDs = [allNodeNames[i] for i in NJnodesInd]

        # -------------------------
        # Optimization over m
        # -------------------------
        max_m = self.num_boosters

        injection_cost = np.full(max_m, np.nan)
        weighted_error = np.full(max_m, np.nan)

        sel_nodes = [None] * max_m
        sel_a = [None] * max_m

        alpha = 10.0

        for k in range(max_m):

            m_val = k + 1

            print(f"\nSolving for m = {m_val}")

            # -------------------------
            # Variables
            # -------------------------
            x = cp.Variable(n, boolean=True)
            a = cp.Variable(n)
            e = cp.Variable(n)

            # -------------------------
            # Constraints
            # -------------------------
            constraints = [

                # bounds
                a >= 0,
                a <= 1,
                e >= 0,

                # budget
                cp.sum(x) == m_val,

                # linking constraint
                a <= x,

                # tracking constraints
                H.T @ a - e <= r_set,

                -H.T @ a - e <= -r_set,
            ]

            # -------------------------
            # Objective
            # -------------------------
            objective = cp.Minimize(
                cp.sum(a)
                + alpha * (W @ e)
            )

            # -------------------------
            # Solve
            # -------------------------
            problem = cp.Problem(
                objective,
                constraints
            )

            problem.solve(
                solver=cp.HIGHS,
                verbose=False
            )
   
            if problem.status not in [
                cp.OPTIMAL,
                cp.OPTIMAL_INACCURATE
            ]:
                raise RuntimeError(
                    f"HiGHS failed for m={m_val}, "
                    f"status={problem.status}"
                )

            # -------------------------
            # Extract solution
            # -------------------------
            x_sol = np.array(x.value).flatten() > 0.5
            a_sol = np.array(a.value).flatten()
            e_sol = np.array(e.value).flatten()

            sel_a[k] = a_sol[a_sol > 1e-8]

            injection_cost[k] = np.sum(a_sol) * 10000

            weighted_error[k] = np.dot(W, e_sol)

            sel_nodes[k] = [
                nodeIDs[i]
                for i in range(n)
                if x_sol[i]
            ]

            print(
                f"Selected nodes for m={m_val}: "
                + ", ".join(sel_nodes[k])
            )
        return injection_cost, weighted_error, sel_nodes



    def create_H_matrix_booster_placement(self, d, cluster_start, cluster_use, th, tq, tstep, bulk_coeff, wallReactionCoeff_val):

            Hfile = self._p("H_" + self.dispname + ".npy")  # plain numpy array, no pickle

            #######################################
            # Part 1: Prompt to Load or Generate H
            if os.path.isfile(Hfile):
                generateH = False

                resp = "N"
                # input(f"{Hfile} exists. Load existing H? Y/N [Y]: ").strip()

                if resp == "" or resp.upper() == "Y":
                    H = np.load(Hfile, allow_pickle=False)

                    print(f"Loaded existing H matrix from {Hfile}")
                else:
                    generateH = True
            else:
                generateH = True


            ############################
            # Simulation settings
            SimDays = 2
            SimTime = SimDays*24*3600    # total simulation time in seconds
            d.setTimeSimulationDuration(SimTime)
            d.setTimeHydraulicStep(th)
            d.setTimeQualityStep(tq)
            d.setTimeReportingStep(tstep)
            d.setTimePatternStep(tstep)

            Ts = SimTime / tq

            ################################


            # ==========================
            # Narrow down the nodes
            # ==========================

            # Get all node names
            node_names = d.getNodeNameID()

            if cluster_start and cluster_use:
                dma_node_names = [name for name in node_names if cluster_start in name]
            elif cluster_start:
                dma_node_names = [name for name in node_names if cluster_start not in name]
            else:
                dma_node_names = node_names

            if not dma_node_names:
                dma_node_names = list(d.getNodeJunctionNameID())
                print(f"No node name contains '{cluster_start}': using all {len(dma_node_names)} junctions of the network.")

            nodeIDs = d.getNodeNameID()
            nodeIDs = np.array(nodeIDs)
            name_to_idx = {name: i for i, name in enumerate(nodeIDs)}
            NJnodesInd      = np.array([name_to_idx[n] for n in dma_node_names])       # 0-based, for array indexing only
            NJnodesInd_epa  = np.array([d.getNodeIndex(n) for n in dma_node_names])    # 1-based, for setNodeSource* calls
            NJnodes = len(NJnodesInd)

            # ==========================
            # Setup chlorine simulation
            # ==========================

            d.setQualityType("chem","Chlorine", "mg/L")

            # Bulk reaction coefficient
            # BUG FIX: previously `bulk = np.array(d.getLinkBulkReactionCoeff()); bulk[:] = bulk`
            # overwrote the incoming parameter and then assigned it to itself (no-op).
            # The caller-supplied coefficient is now actually applied.
            bulk = np.array(d.getLinkBulkReactionCoeff())
            bulk[:] = bulk_coeff
            d.setLinkBulkReactionCoeff(bulk)

            # Initial node quality
            zeroQ = np.zeros(d.NodeCount)
            d.setNodeInitialQuality(zeroQ)

            # Wall reaction coefficient
            # BUG FIX: same self-assignment bug as bulk, fixed the same way.
            wallReactionCoeff = np.array(d.getLinkWallReactionCoeff())
            wallReactionCoeff[:] = 0 #wallReactionCoeff_val
            d.setLinkWallReactionCoeff(wallReactionCoeff)

            already_existing_BS = self.already_existing_BS

            # Time vector length for quality
            m = SimTime // tq + 1

    
            for i in range(len(already_existing_BS)):
                ## Set the setpoint
                d.setNodeSourceType(already_existing_BS[i].idx, already_existing_BS[i].source_type)
                patID = d.addPattern(already_existing_BS[i].id, already_existing_BS[i].series)
                d.setNodeSourcePatternIndex(already_existing_BS[i].idx, patID)
                d.setNodeSourceQuality(already_existing_BS[i].idx, 1)
    
            d.solveCompleteHydraulics()
            
            Q_cons = d.getComputedQualityTimeSeries().NodeQuality
            start_idx = int(round(Ts / 2)) - 1
            Q_cons = np.min(Q_cons[start_idx:, NJnodesInd], axis=0)
    
    
             # Initial node quality
            d.setNodeInitialQuality(zeroQ)

            #####################################################
            # Generate Impulse-Response Matrix H
            #####################################################

            if generateH:
                print("Generating impulse-response matrix H...")

                # Preallocate H (NJnodes × NJnodes)
                H = np.zeros((NJnodes, NJnodes))

                # Pre-compute hydraulics
                d.solveCompleteHydraulics()

                for i in range(NJnodes):
                    print(f"Injection node {i+1} of {NJnodes}...")

                    PAT = np.ones(m)
                    PAT_multiplier = 10000

                    srcIdx = int(NJnodesInd_epa[i])

                    # Create source
                    d.setNodeSourceType(srcIdx, "MASS")
                    patID = d.addPattern("CL2PAT", PAT)
                    d.setNodeSourcePatternIndex(srcIdx, patID)
                    d.setNodeSourceQuality(srcIdx, PAT_multiplier)

                    # Run quality simulation
                    Q = d.getComputedQualityTimeSeries().NodeQuality

                    start_idx = int(round(Ts / 2)) - 1

                    H[i, :] = np.min(Q[start_idx:, NJnodesInd], axis=0)
                        

                    # Cleanup
                    d.deletePattern(patID)
                    d.setNodeSourceType(srcIdx, "CONCEN")
                    d.setNodeSourceQuality(srcIdx, 0)
                    d.setNodeInitialQuality(zeroQ)

                # =====================
                # Save H
                # =====================
                H = H + Q_cons
                np.save(Hfile, np.asarray(H, dtype=float), allow_pickle=False)

                print(f"Saved H to {Hfile}")

                # =====================
                # Visualize H
                # =====================

                X, Y = np.meshgrid(
                    np.arange(1, NJnodes + 1),
                    np.arange(1, NJnodes + 1)
                )

                plt.figure(figsize=(8, 6))

                plt.pcolormesh(X, Y, H, shading="auto")
                plt.colorbar(label="Response")

                plt.xlim(0, NJnodes)
                plt.ylim(0, NJnodes)

                plt.xlabel("Output node")
                plt.ylabel("Injection node")
                plt.title(f"Impulse Response Matrix H for {self.dispname}")

                # Save the figure
                save_path = Path(self.folder) / f"H_{self.dispname}.png"
                plt.savefig(save_path, dpi=300, bbox_inches="tight")

                plt.close()  # Better than plt.show() if you're just saving

            return H, NJnodesInd


    def pareto_front(self, injection_cost, weighted_error):
        # -------------------------
        # Pareto front
        # -------------------------
        max_m = self.num_boosters
        is_pareto = np.ones(max_m, dtype=bool)

        for i in range(max_m):
            for j in range(max_m):
                if (
                    injection_cost[j] <= injection_cost[i]
                    and weighted_error[j] <= weighted_error[i]
                    and (
                        injection_cost[j] < injection_cost[i]
                        or weighted_error[j] < weighted_error[i]
                    )
                ):
                    is_pareto[i] = False
                    break

        plt.figure()

        plt.scatter(injection_cost, weighted_error)

        for k in range(max_m):
            plt.text(
                injection_cost[k],
                weighted_error[k],
                str(k + 1),
                ha="right",
                va="bottom"
            )

        plt.plot(
            injection_cost[is_pareto],
            weighted_error[is_pareto],
            "-r",
            linewidth=1.5,
        )

        plt.scatter(
            injection_cost[is_pareto],
            weighted_error[is_pareto],
            c="r",
            marker="s"
        )

        plt.xlabel("Injection Cost")
        plt.ylabel("Weighted tracking error")
        plt.title("Trade-offs across configurations with Pareto front")
        plt.grid(True)
        plt.legend(["All solutions", "Pareto front"])

        save_path = Path(self.folder) / "pareto_front.png"

        plt.savefig(
            save_path,
            dpi=300,
            bbox_inches="tight"
        )

        plt.close()


    def plot_dma_with_booster_stations(self, d, injection_cost, weighted_error):

        # print(self.booster_station_list)
        # booster_station_list = [
        #     [node for node in stations if node != "T_Zone"]
        #     for stations in self.booster_station_list
        # ]

        booster_station_list = self.booster_station_list
        print(booster_station_list)

        for k in range(self.num_boosters):

            m_val = k + 1  # MATLAB: m = 1:max_m

            print(
                f"Selected nodes for m={m_val}: "
                + ", ".join(booster_station_list[k])
            )

            # EPyT plot (creates figure internally)
            d.plot(
                # highlightnode=sel_nodes[k],
                fontsize=3,
                figure=False,
                title=(
                    f"m = {m_val} | "
                    f"Cost = {injection_cost[k]:.2f} | "
                    f"W^T e = {weighted_error[k]:.2e}"
                )
            )

            ax = plt.gca()

            coords = d.getNodeCoordinates()
            # node_names = d.getNodeNameID()

            booster_idx = [d.getNodeIndex(n) for n in booster_station_list[k]]

            bx = [coords['x'][i] for i in booster_idx]
            by = [coords['y'][i] for i in booster_idx]

            ax.scatter(bx, by, s=3, color='red', zorder=20)

            # Add booster name above each booster node
            for x, y, name in zip(bx, by, booster_station_list[k]):
                ax.text(
                    x,
                    y + 5,          # Vertical offset (adjust if needed)
                    name,
                    fontsize=3,
                    fontweight='bold',
                    color='black',
                    ha='center',    # Center text horizontally
                    va='bottom',    # Place text above the point
                    zorder=21
                )

            booster_handle = Line2D(
                [0], [0],
                marker='o',
                color='red',
                linestyle='None',
                markersize=1,
                label='Booster Station'
            )

            handles, labels = ax.get_legend_handles_labels()
            handles.append(booster_handle)
            labels.append("Booster Station")

            ax.legend(handles, labels, fontsize=5)

            save_path = Path(self.folder) / f"DMA_booster_m_{m_val}.png"

            plt.savefig(
                save_path,
                dpi=300,
                bbox_inches="tight"
            )

            plt.close()



    def booster_placement_gurobi(self, cluster_start, cluster_use):
        start_time = time.time()

        #######################################
        # Network Input File
        inpname = self.network
        d = epanet(inpname)

        # Create H matrix
        H, NJnodesInd = self.create_H_matrix_booster_placement(d, cluster_start, cluster_use, self.th, self.tq, self.tstep, self.bulk, self.wallReactionCoeff)

        # Gurobi Optimization
        injection_cost, weighted_error, sel_nodes = self.booster_placement_gurobi_optimization(d, H, NJnodesInd)

        self.booster_station_list = sel_nodes

        # Pareto front
        self.pareto_front(injection_cost, weighted_error)

        # Plot the Network with highlighted Booster Stations
        self.plot_dma_with_booster_stations(d, injection_cost, weighted_error)

        Results_file = self._p(f"Results_{self.dispname}.npz")

        np.savez(
            Results_file,
            H=H,
            injection_cost=injection_cost,
            weighted_error=weighted_error,
            sel_nodes=np.array(sel_nodes, dtype=object)
        )

        d.unload()

        elapsed_time = time.time() - start_time

        print(f"Elapsed time: {elapsed_time:.3f} seconds")


    def booster_placement_highs(self, cluster_start, cluster_use):
        start_time = time.time()

        #######################################
        # Network Input File
        inpname = self.network
        d = epanet(inpname)

        # Create H matrix
        H, NJnodesInd = self.create_H_matrix_booster_placement(d, cluster_start, cluster_use, self.th, self.tq, self.tstep, self.bulk, self.wallReactionCoeff)

        # Highs Optimization
        injection_cost, weighted_error, sel_nodes = self.booster_placement_highs_optimization(d, H, NJnodesInd)

        self.booster_station_list = sel_nodes

        # Pareto front
        self.pareto_front(injection_cost, weighted_error)

        # Plot the Network with highlighted Booster Stations
        self.plot_dma_with_booster_stations(d, injection_cost, weighted_error)

        Results_file = self._p(f"Results_{self.dispname}.npz")

        np.savez(
            Results_file,
            H=H,
            injection_cost=injection_cost,
            weighted_error=weighted_error,
            sel_nodes=np.array(sel_nodes, dtype=object)
        )

        d.unload()

        elapsed_time = time.time() - start_time

        print(f"Elapsed time: {elapsed_time:.3f} seconds")


    def pat_to_series(self, name:str):
        with open(name, "r") as f:
            lines = f.readlines()
            series = [x.strip() for x in lines]

            for i in range(len(series) - 1, -1, -1):
                x = series[i]
                try:
                    series[i] = float(x.strip())
                except:
                    del series[i]  

        return series


    def plot_booster_schedules(self, num_of_boosters, Ts, th, startStep, endStep, x_opt, patternNum, BoosterNodeIDs, time_h_sub, NJnodes, rcData, dma_node_names, avgRC):
        ####################################
        # Plot booster schedules
        ######################################

        # Store data for all boosters
        all_data = []

        plt.figure()

        for b in range(num_of_boosters):

            idx = np.arange(
                b * Ts + startStep,
                b * Ts + endStep + 1
            )

            idx = idx[idx < len(x_opt)]

            boosterSchedule = x_opt[idx] * patternNum

            # Create time column (5-minute intervals)
            times = pd.date_range(
                start=pd.Timestamp("00:00:00") + pd.Timedelta(seconds=th),
                periods=len(boosterSchedule),
                freq=pd.Timedelta(seconds=th)
            ).strftime("%H:%M:%S")

            # Write PAT file for this booster
            # boosterID = BoosterNodeIDs[b]
            boosterID = BoosterNodeIDs[b]

            # Store this booster's data
            df = pd.DataFrame({
                "time": times,
                "value": boosterSchedule,
                "parameter": "FCL",
                "sensorlocation": boosterID,
                "units": "mg",
                "source": "MASS"
            })

            all_data.append(df)

            patFile = self._p(f"{boosterID}.pat")

            with open(patFile, "w") as fid:

                # fid.write(
                #     f"; Pattern for booster {boosterID}\n"
                # )

                for value in boosterSchedule:
                    fid.write(f"{value:.6f}\n")

            if len(time_h_sub) == len(boosterSchedule):

                plt.plot(
                    time_h_sub,
                    boosterSchedule,
                    linewidth=2,
                    label=boosterID
                )

            else:

                print(
                    f"Length mismatch for booster "
                    f"{b}: "
                    f"time={len(time_h_sub)}, "
                    f"data={len(boosterSchedule)}"
                )


        plt.xlabel("Time (h)")
        plt.ylabel("Dosage (mg)")
        plt.title("Optimal Booster Injection Schedule (subset)")
        plt.grid(True)
        plt.legend()
        plt.tight_layout()

        # Save all booster schedules to one Excel file
        df_all = pd.concat(all_data, ignore_index=True)
        df_all.to_excel(self._p("BoosterSchedules.xlsx"), index=False)
        # excel_path = Path(self.folder) / "BoosterSchedules.xlsx"
        # df_all.to_excel(excel_path, index=False)


        # Residual chlorine plot
        plt.figure()

        for i in range(NJnodes):

            plt.plot(
                time_h_sub,  
                rcData[:, i],
                label=dma_node_names[i]
            )

        plt.xlabel("Time (h)")
        plt.ylabel("Residual Cl₂ (mg/L)")
        plt.title(
            "Residual Chlorine at Sensor Nodes (subset)"
        )

        plt.grid(True)

        plt.legend(
            bbox_to_anchor=(1.05, 1),
            loc="upper left"
        )

        plt.tight_layout()


        # Average residuals bar chart
        plt.figure()

        plt.bar(
            dma_node_names,
            avgRC
        )

        plt.xlabel("Sensor Node")
        plt.ylabel("Avg Residual Cl₂ (mg/L)")
        plt.title(
            "Average Residual Chlorine over 24 h"
        )

        plt.grid(True)

        plt.xticks(rotation=90)

        plt.tight_layout()

        save_path = Path(self.folder) / "Optimal_Booster_Schedules.png"
        plt.savefig(
            save_path,
            dpi=300,
            bbox_inches="tight"
        )

        plt.close()
        

    def create_H_matrix_booster_scheduling(self, SimDays, num_of_boosters, selected_boosters,already_existing_BS_ID, already_existing_BS_SourceType, cluster_start, cluster_use, th, tq, tstep, bulk, wallReactionCoeff):

        d = epanet(self.network)
        # dispname = inpname.split('.')[0]

        ############################
        # Simulation settings
        # SimDays = 8 # 8
        hours = SimDays * 24
        SimTime = SimDays*24*3600    # total simulation time in seconds
        # num = 300 * 1 #12->1h #6->30m #3->15m #1->5m
        # stepHyd      = 300                # 5-min hydraulic step
        # stepQual      = 300                # 5-min quality step
        # stepReport   = 300                # 5-min reporting step

        # th      = num              
        # tq      = num                
        # tstep   = num                
        d.setTimeSimulationDuration(SimTime)
        d.setTimeHydraulicStep(th)
        d.setTimeQualityStep(tq)
        d.setTimeReportingStep(tstep)
        d.setTimePatternStep(tstep)

        Ts = SimTime // tq

        # ==========================
        # Narrow down the nodes
        # ==========================


        ### Setpoint Time Series
        node_ids = d.getNodeNameID()

        # already_existing_BS_ID = ["WTP", "T_Zone", "Area_1", "Area_3"]
        # already_existing_BS_SourceType = ["CONCEN", "MASS", "MASS", "MASS"]
        already_existing_BS = self.already_existing_BS
        

        # for j in range(len(already_existing_BS_ID)):
        #     idx = next(i for i, name in enumerate(node_ids) if name == already_existing_BS_ID[j])
        #     pat_name = already_existing_BS_ID[j] + '.pat'
        #     series = self.pat_to_series(pat_name)

        #     already_existing_BS.append(BoosterStation(
        #         id=already_existing_BS_ID[j],
        #         source_type=already_existing_BS_SourceType[j],
        #         idx=idx,
        #         pattern_name=pat_name,
        #         series=series
        #         ))

        # ==========================
        # Setup chlorine simulation
        # ==========================

        d.setQualityType("chem","Chlorine", "mg/L")

        # Bulk reaction coefficient
        bulk = np.array(d.getLinkBulkReactionCoeff())
        bulk[:] = bulk
        d.setLinkBulkReactionCoeff(bulk)

        # Initial node quality
        zeroQ = np.zeros(d.NodeCount)
        d.setNodeInitialQuality(zeroQ)

        # Wall reaction coefficient
        wallReactionCoeff = np.array(d.getLinkWallReactionCoeff())
        wallReactionCoeff[:] = wallReactionCoeff
        d.setLinkWallReactionCoeff(wallReactionCoeff)

        # Time vector length for quality
        m = SimTime // tq + 1


        ################################
        # Boosters
        ################################
        BaseDemands    = np.array(d.getNodeBaseDemands()[1])
        NodeNames = np.array(d.getNodeNameID())

        if selected_boosters:
            BoosterNodeIDs = selected_boosters
        elif num_of_boosters > len(self.booster_station_list):
            num_of_boosters = len(self.booster_station_list)
            print(f"Number of available Booster Stations:{self.booster_station_list} is smaller that the requested one.")
            BoosterNodeIDs = self.booster_station_list[num_of_boosters-1]
        else:
            BoosterNodeIDs = self.booster_station_list[num_of_boosters-1]

        self.selected_boosters = BoosterNodeIDs


        # ["dist458", "dist1268", "dist1443"]#["dist458", "dist1268", "dist1443"] #['Area_3', 'Area_1', 'T_Zone']#["dist458", "dist1268", "dist1443"]
        BoosterIndices = d.getNodeIndex(BoosterNodeIDs)

        # ==========================
        # Narrow down the nodes
        # ==========================

        # Get all node names
        node_names = d.getNodeNameID()

        if cluster_start and cluster_use:
            dma_node_names = [name for name in node_names if cluster_start in name]
        elif cluster_start:
            dma_node_names = [name for name in node_names if cluster_start not in name]
        else:
            dma_node_names = node_names

        if not dma_node_names:
            dma_node_names = list(d.getNodeJunctionNameID())
            print(f"No node name contains '{cluster_start}': using all {len(dma_node_names)} junctions of the network.")

        nodeIDs = d.getNodeNameID()
        nodeIDs = np.array(nodeIDs)
        name_to_idx = {name: i for i, name in enumerate(nodeIDs)}
        # NJnodesInd = np.array([name_to_idx[n] for n in dma_node_names])
        NJnodesInd      = np.array([name_to_idx[n] for n in dma_node_names])       # 0-based, for array indexing only
        NJnodesInd_epa  = np.array([d.getNodeIndex(n) for n in dma_node_names])    # 1-based, for setNodeSource* calls
        NJnodes = len(NJnodesInd)



        ######################################
        # Testing
        ######################################
        # ts = d.getComputedHydraulicTimeSeries() -> Problem -- if 'state' in attrs: (In epyt epanet)
        d.solveCompleteHydraulics()

        print("EPyT version test")


        try:
            ts = d.getComputedHydraulicTimeSeries()
            print("Success")
        except Exception as e:
            import traceback
            print("ERROR:", e)
            traceback.print_exc()

        ######################################



        # Simulation Variables
        patternNum = 10000

        bulkGlobal = self.bulk
        wallReactCoef = self.wallReactionCoeff

        # Optimization variables
        # Ub      = 0.5   # 0.6
        # Lb      = 0.1   # 0.3
        # ref_val = 0.3   # Do no use it (ref_val = 0)
        Ub      = self.Ub
        Lb      = self.Lb
        ref_val = self.ref_val


        # Penalty weights
        lambda_ = 1e5   # bounds penalty (lamda)
        gamma  = 1e6    #1e3  # variation penalty on x(k)-x(k-1)   % 1e26
        mu = 10  # penalty on the sum of total injected chlorine

        d.setLinkWallReactionCoeff(wallReactionCoeff)
        d.setLinkBulkReactionCoeff(bulk)
        d.setTimeSimulationDuration(SimTime)
        d.setTimeHydraulicStep(th)
        d.setTimeQualityStep(tq)
        d.setTimeReportingStep(tstep)
        d.setTimePatternStep(tstep)

        # save file with 
        tmpInpFile  = self._p('sim_' + self.dispname + '.inp')
        d.saveInputFile(tmpInpFile)
        d.unload()


        ############################
        d=epanet(tmpInpFile)

        d.setLinkWallReactionCoeff(wallReactionCoeff)
        d.setLinkBulkReactionCoeff(bulk)
        d.setTimeSimulationDuration(SimTime)
        d.setTimeHydraulicStep(th)
        d.setTimeQualityStep(tq)
        d.setTimeReportingStep(tstep)
        d.setTimePatternStep(tstep)

        if not all([
            d.getTimeSimulationDuration() == SimTime,
            d.getTimeHydraulicStep() == th,
            d.getTimeQualityStep() == tq,
            d.getTimePatternStep() == tstep,
            d.getTimeReportingStep() == tstep
        ]):
            raise ValueError("Wrong simulation settings!")

        # Booster info
        boosterTag = "_".join(BoosterNodeIDs)
        bulkStr = f"{bulkGlobal:.1f}".replace(".", "p")
        wallStr = f"{wallReactCoef:.1f}".replace(".", "p")

        Hfile = self._p(
            f"H_{self.dispname}_{hours}h_{th}c_{tq}r_{tstep}s_"
            f"Bulk_{bulkStr}_Wall_{wallStr}_Boosters_{boosterTag}.h5"
        )

        if h5py is None:
            Hfile = Hfile[:-3] + ".npz"   # same cache, stored without h5py

        print(Hfile)

        d.solveCompleteHydraulics()

        d_2 = epanet(tmpInpFile)

        d_2.setLinkWallReactionCoeff(wallReactionCoeff)
        d_2.setLinkBulkReactionCoeff(bulk)
        d_2.setTimeSimulationDuration(SimTime)
        d_2.setTimeHydraulicStep(th)
        d_2.setTimeQualityStep(tq)
        d_2.setTimeReportingStep(tstep)
        d_2.setTimePatternStep(tstep)

        for i in range(len(already_existing_BS)):
            ## Set the setpoint
            d_2.setNodeSourceType(already_existing_BS[i].idx, already_existing_BS[i].source_type)
            patID = d_2.addPattern(already_existing_BS[i].id, already_existing_BS[i].series)
            d_2.setNodeSourcePatternIndex(already_existing_BS[i].idx, patID)
            d_2.setNodeSourceQuality(already_existing_BS[i].idx, 1)

        d_2.solveCompleteHydraulics()
        
        Q_cons = d_2.getComputedQualityTimeSeries().NodeQuality

        Q_cons = Q_cons[:, NJnodesInd]

        d_2.unload()

        #######################################
        # Part 1: Prompt to Load or Generate H
        if os.path.isfile(Hfile):
            generateH = False

            resp = "Y"  # was: input("... Load existing H? Y/N [Y]: ") - no console in QGIS
            print(f"{Hfile} exists - loading the existing H matrix.")

            if resp == "" or resp.upper() == "Y":
                H = np.empty((Ts, num_of_boosters), dtype=object)
                with _open_h_cache(Hfile, "r") as hf:
                    for b in range(num_of_boosters):
                        data = hf[f"H_b{b}"][:]          # shape: (Ts, NJnodes, Ts)
                        for t in range(Ts):
                            H[t, b] = data[t, :, :].T    # restore to (Ts, NJnodes)

                print(f"Loaded existing H matrix from {Hfile}")
            else:
                generateH = True
        else:
            generateH = True

        #####################################################
        # Generate Impulse-Response Matrix H
        #####################################################

        if (not os.path.isfile(Hfile)) or generateH:
            print(f"Generating impulse-response matrix H ({Ts}×{NJnodes}×{num_of_boosters})...")

            # Htemp = [[None for _ in range(numBoosters)] for _ in range(Ts)]
            H = [[None for _ in range(num_of_boosters)] for _ in range(Ts)]

            inpFile = tmpInpFile
            baseInp = inpFile 

            if not os.path.exists(baseInp):
                raise FileNotFoundError(f'Network input file "{baseInp}" not found.')

            for b in range(num_of_boosters):

                dloc = epanet(baseInp)
                # d.unload()

                d.setLinkWallReactionCoeff(wallReactionCoeff)
                d.setLinkBulkReactionCoeff(bulk)
                d.setTimeSimulationDuration(SimTime)
                d.setTimeHydraulicStep(th)
                d.setTimeQualityStep(tq)
                d.setTimeReportingStep(tstep)
                d.setTimePatternStep(tstep)
                idxB = BoosterIndices[b]

                dloc.setNodeInitialQuality(np.zeros(dloc.NodeCount))

                # for i in range(len(already_existing_BS_ID)):
                #     ## Set the setpoint
                #     dloc.setNodeSourceType(already_existing_BS[i].idx, already_existing_BS[i].source_type)
                #     patID = dloc.addPattern(already_existing_BS[i].id, already_existing_BS[i].series)
                #     dloc.setNodeSourcePatternIndex(already_existing_BS[i].idx, patID)
                #     dloc.setNodeSourceQuality(already_existing_BS[i].idx, 1)

                patternID = "impulse"
                patIdx = dloc.addPattern(patternID, np.zeros(Ts))

                dloc.setNodeSourceType(idxB, "MASS")
                dloc.setNodeSourceQuality(idxB, 1.0)
                dloc.setNodeSourcePatternIndex(idxB, patIdx)

                localH = np.zeros((Ts, NJnodes, Ts))

                for t in range(Ts):
                    # print(f"Booster {b+1}/{numBoosters}, Step {t}/{Ts}...")
                    print(f"Booster {b+1}/{num_of_boosters}, Step {t+1}/{Ts}...")

                    patVec = np.zeros(Ts)
                    patVec[t] = patternNum

                    dloc.setPattern(patIdx, patVec)
                    
                    Q = dloc.getComputedQualityTimeSeries().NodeQuality
                    
                    # 🔥 CRITICAL FIX (MATLAB equivalence)
                    Q = Q[:, NJnodesInd]   # not Q[:, ...]

                    localH[:, :, t] = Q[:Ts, :]
                    # localH[:, :, t] = Q[1:, :]  # skip first row, equivalent to MATLAB's 2:end

                dloc.deletePattern(patternID)
                dloc.unload()

                for t in range(Ts):
                    H[t][b] = localH[:, :, t]

            with _open_h_cache(Hfile, "w") as hf:
                for b in range(num_of_boosters):
                    data = np.zeros((Ts, NJnodes, Ts), dtype=np.float32)
                    for t in range(Ts):
                        data[t, :, :] = H[t][b].T        # store as (Ts, NJnodes, Ts)
                    hf.create_dataset(f"H_b{b}", data=data, compression="gzip")

            print(f"Saved H to {Hfile}")

        return BoosterNodeIDs, tmpInpFile, Ts, NJnodes, mu, gamma, lambda_, dma_node_names, NJnodesInd, patternNum, H, Q_cons


    def compute_carryover(self, H, u_full, win_start, win_steps, num_of_boosters, numSensorNodes):
        """Sum contributions from all doses applied in PAST windows, evaluated
        at this window's timesteps. H is an object array — H[t, b] is a
        (576, numSensorNodes) ndarray, not a slice of a dense 4D tensor.
        NumPy fancy indexing across all four axes at once does not work here."""
        Tw = len(win_steps)
        r_win = np.zeros((Tw, numSensorNodes))
        if win_start == 0:
            return r_win
        for b in range(num_of_boosters):
            for t_global in range(win_start):
                dose = u_full[t_global, b]
                if dose == 0.0:
                    continue
                r_win += dose * H[t_global, b][win_steps, :]
        return r_win


    def booster_scheduling_gurobi_optimization(self, Ts, tq, selectedIndices, num_of_boosters, NJnodes, mu, gamma, lambda_, Ub, Lb, ref_val, H, Q_cons):
        # If the file exist
        os.environ["GRB_LICENSE_FILE"] = self.gurobi_environ_lic

        import gurobipy as gp
        from gurobipy import GRB

        # Unify H into numpy object array regardless of load/generate path
        # if generateH:
        H_unified = np.empty((Ts, num_of_boosters), dtype=object)
        for t in range(Ts):
            for b in range(num_of_boosters):
                H_unified[t, b] = H[t][b]   # from list-of-lists
        H = H_unified

        H = H[:, selectedIndices]
        print(f"H shape: {H.shape}")
        print(f"H[1,1] shape: {H[1,1].shape}")

        #################################
        # Part 2: Optimization with soft bounds & variation penalty
        #################################
        # Dimensions
        TotalX = Ts * num_of_boosters
        Total = Ts * NJnodes
        num_slack = 2 * Total
        numSensorNodes = NJnodes

        Q_cons_full = Q_cons

        # ── Dimensions ──────────────────────────────────────────────────────────
        TotalX = Ts * num_of_boosters
        Total = Ts * NJnodes
        num_slack = 2 * Total
        numSensorNodes = NJnodes

        # W = 144   # window steps (12 hours)
        # N = 48    # apply steps (4 hours)

        W_hours = 12
        # 40 + 8   # Largest node age + typical decay tail safety
        W = int(W_hours * 3600 / tq)
        N = int(W / 3)     # apply steps 

        u_full = np.zeros((Ts, num_of_boosters))
        u_prev = np.zeros(num_of_boosters)

        for win_start in range(0, Ts, N):
            win_end   = min(win_start + W, Ts)
            win_steps = np.arange(win_start, win_end)
            Tw        = len(win_steps)

            TotalX_w    = Tw * num_of_boosters
            Total_w     = Tw * numSensorNodes
            num_slack_w = 2 * Total_w

            print(f'MPC window {win_start}-{win_end-1} (Tw={Tw})...')

            # ── Build D (response of THIS window's decision vars on THIS window) ──
            D = sparse.lil_matrix((Total_w, TotalX_w))
            for b in range(num_of_boosters):
                for t in range(Tw):
                    global_t = win_steps[t]
                    col      = b * Tw + t
                    h_full   = H[global_t, b]
                    h_win    = h_full[win_steps, :]
                    D[:, col] = h_win.reshape(-1, order='F')
            D = D.tocsr()

            # ── Baseline: existing chlorination + carryover from PAST windows ─────
            Qc_win = Q_cons_full[win_steps, :]                        # Tw × numSensorNodes
            r_win  = self.compute_carryover(H, u_full, win_start, win_steps, num_of_boosters, numSensorNodes)
            baseline_win = (Qc_win + r_win).reshape(-1, order='F')    # Total_w

            # ── Bounds & reference now target TOTAL concentration, not D@x alone ──
            Ub_vec = Ub * np.ones(Total_w) - baseline_win
            Lb_vec = Lb * np.ones(Total_w) - baseline_win
            ref    = ref_val * np.ones(Total_w) - baseline_win

            # ── Constraint matrix ──────────────────────────────────────────────────
            # A1: D@x - slack_b ≤ Ub  →  slack_b can absorb an UPPER violation.
            # (Original had +eye here, which made slack_b structurally useless —
            #  that's what caused your status-3 infeasibility. Don't revert this.)
            A1 = sparse.hstack([D,  sparse.csr_matrix((Total_w, Total_w)), -sparse.eye(Total_w)], format='csr')
            A2 = sparse.hstack([-D, -sparse.eye(Total_w), sparse.csr_matrix((Total_w, Total_w))], format='csr')
            A  = sparse.vstack([A1, A2], format='csr')

            rhs = np.concatenate([Ub_vec, -Lb_vec])

            # ── Diagnostics — check BEFORE trusting the solve ──────────────────────
            print("Ub violation (baseline only):", (Q_cons_full - Ub).max())
            print("Lb violation (baseline only):", (Lb - Q_cons_full).max())

            # ── Gurobi model ───────────────────────────────────────────────────────
            m = gp.Model()
            m.Params.OutputFlag = 0

            nvars_w = TotalX_w + num_slack_w
            lb_w = np.zeros(nvars_w)
            ub_w = np.concatenate([np.ones(TotalX_w) * 1e4, np.full(num_slack_w, GRB.INFINITY)])

            x = m.addMVar(shape=nvars_w, lb=lb_w, ub=ub_w, vtype=GRB.CONTINUOUS)
            m.addMConstr(A, x, '<', rhs)

            # ── Quadratic objective (MATLAB-Gurobi convention: no 0.5 factor) ──────
            Qxx = D.T @ D + mu * sparse.eye(TotalX_w, format='csr')
            Qxx = Qxx.tolil()

            for b in range(num_of_boosters):
                for t in range(1, Tw):
                    idx      = b * Tw + t
                    prev_idx = idx - 1
                    Qxx[idx,      idx]      += gamma
                    Qxx[prev_idx, prev_idx] += gamma
                    Qxx[idx,      prev_idx] -= gamma
                    Qxx[prev_idx, idx]      -= gamma

            for b in range(num_of_boosters):
                first_idx = b * Tw
                Qxx[first_idx, first_idx] += gamma

            Qxx = Qxx.tocsr()

            Q_full = sparse.block_diag(
                [Qxx, sparse.csr_matrix((num_slack_w, num_slack_w))],
                format='csc'
            )
            Q_full = (Q_full + Q_full.T) / 2

            c_base     = np.concatenate([-2 * (D.T @ ref), np.zeros(num_slack_w)])
            c_slack    = np.concatenate([np.zeros(TotalX_w), lambda_ * np.ones(num_slack_w)])
            c_boundary = np.zeros(TotalX_w)
            for b in range(num_of_boosters):
                first_idx = b * Tw
                c_boundary[first_idx] = -2 * gamma * u_prev[b]

            obj_linear = c_base + c_slack + np.concatenate([c_boundary, np.zeros(num_slack_w)])

            m.setMObjective(2 * Q_full, obj_linear, 0.0, sense=GRB.MINIMIZE)
            m.optimize()

            if m.Status != GRB.OPTIMAL:
                raise RuntimeError(f'MPC window {win_start}-{win_end-1} failed: status {m.Status}')

            x_win  = x.X[:TotalX_w]
            u_win  = x_win.reshape((Tw, num_of_boosters), order='F')

            apply_n = min(N, Tw)
            u_full[win_steps[:apply_n], :] = u_win[:apply_n, :]
            u_prev = u_win[apply_n - 1, :]

            # ── Slack sanity check — do this EVERY window, not after the fact ──────
            slack_a = x.X[TotalX_w:TotalX_w + Total_w]
            slack_b = x.X[TotalX_w + Total_w:]
            print(f"  slack_a max: {slack_a.max():.4f} | slack_b max: {slack_b.max():.4f}")

        # ── Reconstruct x_opt ───────────────────────────────────────────────────
        x_opt = u_full.reshape(-1, order='F')

        # ── Reconstruct Y (TOTAL chlorine, not just the optimized contribution) ──
        Y = np.zeros((Ts, numSensorNodes))

        for win_start in range(0, Ts, N):
            win_end   = min(win_start + W, Ts)
            print(f"Checking window {win_start}-{win_end-1}")
            win_steps = np.arange(win_start, win_end)
            Tw        = len(win_steps)
            TotalX_w  = Tw * num_of_boosters
            Total_w   = Tw * numSensorNodes

            D = sparse.lil_matrix((Total_w, TotalX_w))
            for b in range(num_of_boosters):
                for t in range(Tw):
                    global_t = win_steps[t]
                    col      = b * Tw + t
                    h_win    = H[global_t, b][win_steps, :]
                    D[:, col] = h_win.reshape(-1, order='F')
            D = D.tocsr()

            Qc_win = Q_cons_full[win_steps, :]
            r_win  = self.compute_carryover(H, u_full, win_start, win_steps, num_of_boosters, numSensorNodes)

            x_win = u_full[win_steps, :].reshape(-1, order='F')
            Y_vec = D @ x_win + (Qc_win + r_win).reshape(-1, order='F')
            Y[win_steps, :] = Y_vec.reshape((Tw, numSensorNodes), order='F')

        print(Y.shape)
        u_opt = u_full

        return x_opt, Y


    def booster_scheduling_osqp_optimization(self, Ts, tq, selectedIndices, num_of_boosters,
                                          NJnodes, mu, gamma, lambda_, Ub, Lb, ref_val,
                                          H, Q_cons):

        import osqp
        import scipy.sparse as sp

        H_unified = np.empty((Ts, num_of_boosters), dtype=object)
        for t in range(Ts):
            for b in range(num_of_boosters):
                H_unified[t, b] = H[t][b]
        H = H_unified
        H = H[:, selectedIndices]

        numSensorNodes = NJnodes
        Q_cons_full = Q_cons

        W_hours = 12
        W = int(W_hours * 3600 / tq)
        N = int(W / 3)

        u_full = np.zeros((Ts, num_of_boosters))
        u_prev = np.zeros(num_of_boosters)

        first_window = True

        for win_start in range(0, Ts, N):
            win_end   = min(win_start + W, Ts)
            win_steps = np.arange(win_start, win_end)
            Tw        = len(win_steps)

            TotalX_w    = Tw * num_of_boosters
            Total_w     = Tw * numSensorNodes
            num_slack_w = 2 * Total_w

            print(f"MPC window {win_start}-{win_end-1} (Tw={Tw})")

            D = sp.lil_matrix((Total_w, TotalX_w))
            for b in range(num_of_boosters):
                for t in range(Tw):
                    global_t = win_steps[t]
                    col      = b * Tw + t
                    h_full   = H[global_t, b]
                    h_win    = h_full[win_steps, :]
                    D[:, col] = h_win.reshape(-1, order='F')
            D = D.tocsc()

            Qc_win = Q_cons_full[win_steps, :]
            r_win  = self.compute_carryover(H, u_full, win_start, win_steps,
                                            num_of_boosters, numSensorNodes)
            baseline_win = (Qc_win + r_win).reshape(-1, order='F')

            Ub_vec = Ub * np.ones(Total_w) - baseline_win
            Lb_vec = Lb * np.ones(Total_w) - baseline_win
            ref    = ref_val * np.ones(Total_w) - baseline_win

            Qxx = (D.T @ D + mu * sp.eye(TotalX_w, format='csr')).tolil()

            for b in range(num_of_boosters):
                for t in range(1, Tw):
                    idx      = b * Tw + t
                    prev_idx = idx - 1
                    Qxx[idx,      idx]      += gamma
                    Qxx[prev_idx, prev_idx] += gamma
                    Qxx[idx,      prev_idx] -= gamma
                    Qxx[prev_idx, idx]      -= gamma
                first_idx = b * Tw
                Qxx[first_idx, first_idx] += gamma

            Qxx = Qxx.tocsc()

            # ── DIAGNOSTIC: run once, look at the number, don't skip it again ──
            if first_window:
                cond_est = np.linalg.cond(Qxx.toarray())
                print(f"  [DIAGNOSTIC] cond(Qxx) window 0: {cond_est:.3e}  "
                    f"(gamma/mu ratio = {gamma/mu:.3e})")
                first_window = False

            P_u = 2 * Qxx
            P = sp.block_diag([P_u, sp.csc_matrix((num_slack_w, num_slack_w))], format='csc')
            P = (P + P.T) * 0.5
            P = P + 1e-6 * sp.eye(P.shape[0], format='csc')

            q_base     = -2 * (D.T @ ref)
            q_slack    = lambda_ * np.ones(num_slack_w)
            c_boundary = np.zeros(TotalX_w)
            for b in range(num_of_boosters):
                first_idx = b * Tw
                c_boundary[first_idx] = -2 * gamma * u_prev[b]

            q = np.concatenate([q_base + c_boundary, q_slack])

            A_top = sp.hstack([D, -sp.eye(Total_w), sp.csc_matrix((Total_w, Total_w))])
            A_bot = sp.hstack([-D, sp.csc_matrix((Total_w, Total_w)), -sp.eye(Total_w)])
            I_slack = sp.eye(num_slack_w)
            A_slack = sp.hstack([sp.csr_matrix((num_slack_w, TotalX_w)), I_slack])
            I_u = sp.eye(TotalX_w)
            A_u = sp.hstack([I_u, sp.csr_matrix((TotalX_w, num_slack_w))])
            A = sp.vstack([A_top, A_bot, A_slack, A_u], format='csc')

            l = np.concatenate([
                -np.inf * np.ones(2 * Total_w),
                np.zeros(num_slack_w),
                np.zeros(TotalX_w)
            ])
            u = np.concatenate([
                Ub_vec,
                -Lb_vec,
                np.inf * np.ones(num_slack_w),
                np.ones(TotalX_w) * 1e4
            ])

            prob = osqp.OSQP()
            prob.setup(P=P, q=q, A=A, l=l, u=u,
                    warm_starting=True, verbose=False,
                    eps_abs=1e-6, eps_rel=1e-6,
                    eps_prim_inf=1e-7, eps_dual_inf=1e-7,
                    max_iter=200000,
                    polishing=True,
                    adaptive_rho=True,
                    adaptive_rho_interval=25,
                    scaling=40)          # <- real lever: more Ruiz equilibration passes,
                                            #    not the vacuous uniform-divide I told you before
            res = prob.solve()

            if res.info.status == "solved":
                pass
            elif res.info.status == "solved inaccurate":
                print(f"  WARNING: window {win_start}-{win_end-1} solved inaccurately "
                    f"(prim_res={res.info.prim_res:.2e}, dual_res={res.info.dual_res:.2e}) — using anyway")
            else:
                raise RuntimeError(f"MPC window {win_start}-{win_end-1} failed ({res.info.status})")

            x_win = res.x[:TotalX_w]
            u_win = x_win.reshape((Tw, num_of_boosters), order='F')

            apply_n = min(N, Tw)
            u_full[win_steps[:apply_n], :] = u_win[:apply_n, :]
            u_prev = u_win[apply_n - 1, :]

            slack_plus  = res.x[TotalX_w:TotalX_w + Total_w]
            slack_minus = res.x[TotalX_w + Total_w:]
            print(f"  slack_plus max: {slack_plus.max():.4f} | slack_minus max: {slack_minus.max():.4f}")

        x_opt = u_full.reshape(-1, order='F')

        Y = np.zeros((Ts, numSensorNodes))
        for win_start in range(0, Ts, N):
            win_end   = min(win_start + W, Ts)
            print(f"Checking window {win_start}-{win_end-1}")
            win_steps = np.arange(win_start, win_end)
            Tw        = len(win_steps)
            TotalX_w  = Tw * num_of_boosters
            Total_w   = Tw * numSensorNodes

            D = sp.lil_matrix((Total_w, TotalX_w))
            for b in range(num_of_boosters):
                for t in range(Tw):
                    global_t = win_steps[t]
                    col      = b * Tw + t
                    h_win    = H[global_t, b][win_steps, :]
                    D[:, col] = h_win.reshape(-1, order='F')
            D = D.tocsr()

            Qc_win = Q_cons_full[win_steps, :]
            r_win  = self.compute_carryover(H, u_full, win_start, win_steps,
                                            num_of_boosters, numSensorNodes)

            x_win = u_full[win_steps, :].reshape(-1, order='F')
            Y_vec = D @ x_win + (Qc_win + r_win).reshape(-1, order='F')
            Y[win_steps, :] = Y_vec.reshape((Tw, numSensorNodes), order='F')

        print(Y.shape)
        return x_opt, Y


    def booster_scheduling_gurobi(self, num_of_boosters, selected_boosters, list_of_already_existing_BS_ID, already_existing_BS_SourceType, cluster_start, cluster_use):
        start_time = time.time()

        #######################################
        # Network Input File
        BoosterNodeIDs, tmpInpFile, Ts, NJnodes, mu, gamma, lambda_, dma_node_names, NJnodesInd, patternNum, H, Q_cons = self.create_H_matrix_booster_scheduling(self.SimDays, num_of_boosters, selected_boosters, list_of_already_existing_BS_ID, already_existing_BS_SourceType, cluster_start, cluster_use, self.th, self.tq, self.tstep, self.bulk, self.wallReactionCoeff)

        num_of_boosters = len(BoosterNodeIDs)

        # MATLAB ismember equivalent
        selectedIndices = []

        for booster in BoosterNodeIDs:
            if booster not in BoosterNodeIDs:
                raise ValueError(
                    f"Booster '{booster}' not found in BoosterNodeIDs."
                )

            selectedIndices.append(BoosterNodeIDs.index(booster))


        # Gurobi Optimization
        x_opt, Y = self.booster_scheduling_gurobi_optimization(Ts, self.tq, selectedIndices, num_of_boosters, NJnodes, mu, gamma, lambda_, self.Ub, self.Lb, self.ref_val, H, Q_cons)



        # After H generation loop
        d = epanet(tmpInpFile)
        d.solveCompleteHydraulics()

        ##################################################################
        # Initialize new variables
        startStep = 0
        endStep = min(int(self.SimDays*24 * 3600 / self.tq), Ts - 1)

        rcData = Y[startStep:endStep + 1, :]

        avgRC = np.mean(rcData, axis=0)

        time_h = np.arange(Ts) * (self.tq / 3600)

        time_h_sub = time_h[startStep:endStep + 1]

        d.solveCompleteHydraulics()

        # print(tmpInpFile)
        # d_3 = epanet(tmpInpFile)
        # ts = d_3.getComputedHydraulicTimeSeries()
        # DemandMatrix = ts.Demand[:, NJnodesInd]
        # d_3.unload()

        # chlorine_sum = 0.0

        # for b in range(num_of_boosters):

        #     idx = np.arange(
        #         b * Ts + startStep,
        #         b * Ts + endStep + 1
        #     )

        #     chlorine_sum += np.sum(
        #         x_opt[idx] * patternNum
        #     )

        # chlorine_sum *= self.tq / 60

        # print(
        #     f"Chlorine Concentration Used : {chlorine_sum:.2f}"
        # )


        # # Out of bounds metric only the inside 48 Hours (24 - 72)  (Do it for Optimal and Constant)
        # percOutOfBounds = PercentageOutOfBounds(
        #     self.Lb,
        #     self.Ub,
        #     rcData
        # )

        # print(
        #     f"Percentage out of bounds : {percOutOfBounds}"
        # )

        # print(
        #     f"Percentage out of bounds : "
        #     f"{PercentageOutOfBounds(self.Lb-0.1, self.Ub+0.1, rcData)}"
        # )


        # volumeOutOfBounds = VolumeOutOfBounds(
        #     self.Lb,
        #     self.Ub,
        #     rcData,
        #     DemandMatrix[startStep:endStep + 1, :],
        #     self.th / 3600
        # )

        # print(
        #     f"Percentage of Volume out of bounds : "
        #     f"{volumeOutOfBounds}"
        # )


        # RelaxedVolumeOutOfBounds = VolumeOutOfBounds(
        #     self.Lb - 0.1,
        #     self.Ub + 0.1,
        #     rcData,
        #     DemandMatrix[startStep:endStep + 1, :],
        #     self.th / 3600
        # )

        # print(
        #     f"Relaxed Percentage of Volume out of bounds : "
        #     f"{RelaxedVolumeOutOfBounds}"
        # )


        # relaxedPercOutOfBounds = RelaxedOutOfBoundsScore(
        #     self.Lb,
        #     self.Ub,
        #     rcData
        # )

        # print(
        #     f"Relaxed Percentage out of bounds : "
        #     f"{relaxedPercOutOfBounds}"
        # )

        d.unload()  

        self.plot_booster_schedules(num_of_boosters, Ts, self.th, startStep, endStep, x_opt, patternNum, BoosterNodeIDs, time_h_sub, NJnodes, rcData, dma_node_names, avgRC)

        # Runtime
        elapsed_time = time.time() - start_time

        print(
            f"Elapsed time: {elapsed_time:.3f} seconds"
        )


    def booster_scheduling_osqp(self, num_of_boosters, selected_boosters, list_of_already_existing_BS_ID, already_existing_BS_SourceType, cluster_start, cluster_use):
        start_time = time.time()

        #######################################
        # Network Input File
        BoosterNodeIDs, tmpInpFile, Ts, NJnodes, mu, gamma, lambda_, dma_node_names, NJnodesInd, patternNum, H, Q_cons = self.create_H_matrix_booster_scheduling(self.SimDays, num_of_boosters, selected_boosters, list_of_already_existing_BS_ID, already_existing_BS_SourceType, cluster_start, cluster_use, self.th, self.tq, self.tstep, self.bulk, self.wallReactionCoeff)

        num_of_boosters = len(BoosterNodeIDs)

        # MATLAB ismember equivalent
        selectedIndices = []

        for booster in BoosterNodeIDs:
            if booster not in BoosterNodeIDs:
                raise ValueError(
                    f"Booster '{booster}' not found in BoosterNodeIDs."
                )

            selectedIndices.append(BoosterNodeIDs.index(booster))


        # Gurobi Optimization
        x_opt, Y = self.booster_scheduling_osqp_optimization(Ts, self.tq, selectedIndices, num_of_boosters, NJnodes, mu, gamma, lambda_, self.Ub, self.Lb, self.ref_val, H, Q_cons)

        # After H generation loop
        d = epanet(tmpInpFile)
        d.solveCompleteHydraulics()

        ##################################################################
        # Initialize new variables
        startStep = 0
        endStep = min(int(self.SimDays*24 * 3600 / self.tq), Ts - 1)

        rcData = Y[startStep:endStep + 1, :]

        avgRC = np.mean(rcData, axis=0)

        time_h = np.arange(Ts) * (self.tq / 3600)

        time_h_sub = time_h[startStep:endStep + 1]

        d.solveCompleteHydraulics()

        ts = d.getComputedHydraulicTimeSeries()
        DemandMatrix = ts.Demand[:, NJnodesInd]

        chlorine_sum = 0.0

        for b in range(num_of_boosters):

            idx = np.arange(
                b * Ts + startStep,
                b * Ts + endStep + 1
            )

            chlorine_sum += np.sum(
                x_opt[idx] * patternNum
            )

        chlorine_sum *= self.tq / 60

        print(
            f"Chlorine Concentration Used : {chlorine_sum:.2f}"
        )


        # Out of bounds metric only the inside 48 Hours (24 - 72)  (Do it for Optimal and Constant)
        percOutOfBounds = PercentageOutOfBounds(
            self.Lb,
            self.Ub,
            rcData
        )

        print(
            f"Percentage out of bounds : {percOutOfBounds}"
        )

        print(
            f"Percentage out of bounds : "
            f"{PercentageOutOfBounds(self.Lb-0.1, self.Ub+0.1, rcData)}"
        )


        volumeOutOfBounds = VolumeOutOfBounds(
            self.Lb,
            self.Ub,
            rcData,
            DemandMatrix[startStep:endStep + 1, :],
            self.th / 3600
        )

        print(
            f"Percentage of Volume out of bounds : "
            f"{volumeOutOfBounds}"
        )


        RelaxedVolumeOutOfBounds = VolumeOutOfBounds(
            self.Lb - 0.1,
            self.Ub + 0.1,
            rcData,
            DemandMatrix[startStep:endStep + 1, :],
            self.th / 3600
        )

        print(
            f"Relaxed Percentage of Volume out of bounds : "
            f"{RelaxedVolumeOutOfBounds}"
        )


        relaxedPercOutOfBounds = RelaxedOutOfBoundsScore(
            self.Lb,
            self.Ub,
            rcData
        )

        print(
            f"Relaxed Percentage out of bounds : "
            f"{relaxedPercOutOfBounds}"
        )

        d.unload() 
        self.plot_booster_schedules(num_of_boosters, Ts, self.th, startStep, endStep, x_opt, patternNum, BoosterNodeIDs, time_h_sub, NJnodes, rcData, dma_node_names, avgRC)

        # Runtime
        elapsed_time = time.time() - start_time

        print(
            f"Elapsed time: {elapsed_time:.3f} seconds"
        )





    def analyze_booster_simulation(
            self,
            booster_excel='BoosterSchedules.xlsx',
            existing_excel='existingBS.xlsx',
            threshold=0.8
    ):
        """
        Analyze optimized and existing booster schedules.

        Excel format:
            time
            value
            parameter
            sensorlocation
            units
            source

        The order inside Excel is preserved.
        Patterns are created using the value column exactly
        in the provided order.
        """

        required_columns = [
            "time",
            "value",
            "sensorlocation",
            "source"
        ]


        # =================================================
        # Load Excel file
        # =================================================

        def load_booster_file(filename):

            df = pd.read_excel(filename)


            for col in required_columns:

                if col not in df.columns:

                    raise ValueError(
                        f"Missing column '{col}' in {filename}"
                    )


            # Convert decimal comma if necessary

            if df["value"].dtype == object:

                df["value"] = (
                    df["value"]
                    .astype(str)
                    .str.replace(",", ".")
                    .astype(float)
                )

            else:

                df["value"] = (
                    df["value"]
                    .astype(float)
                )


            # IMPORTANT:
            # Do NOT sort by time.
            # Excel order is the pattern order.

            return df



        # =================================================
        # Load optimized and existing boosters
        # =================================================

        df_opt = load_booster_file(
            booster_excel
        )


        df_existing = None

        if existing_excel and os.path.isfile(existing_excel):

            df_existing = load_booster_file(
                existing_excel
            )



        # =================================================
        # Optimized booster series
        # Only used for plotting
        # =================================================

        optimized_series = {}


        for booster, group in df_opt.groupby(
                "sensorlocation",
                sort=False
        ):

            optimized_series[booster] = (
                group["value"]
                .to_numpy()
            )



        # =================================================
        # Plot optimized schedules only
        # =================================================

        plt.figure(
            figsize=(10,5)
        )


        for name, series in optimized_series.items():

            plt.plot(
                series,
                linewidth=2,
                label=name
            )


        plt.xlabel(
            "Time step"
        )

        plt.ylabel(
            "Dosage"
        )

        plt.title(
            "Optimal Booster Injection Schedule"
        )

        plt.grid(True)

        plt.legend()

        plt.tight_layout()


        plt.savefig(
            self.folder / "optimized_booster_schedules.png",
            dpi=300,
            bbox_inches="tight"
        )


        plt.close()



        # =================================================
        # Combine optimized + existing boosters
        # =================================================

        df_all = pd.concat(
            [
                df_opt,
                df_existing
            ] if df_existing is not None else [df_opt],
            ignore_index=True
        )



        booster_series = {}

        booster_source = {}



        for booster, group in df_all.groupby(
                "sensorlocation",
                sort=False
        ):

            # Keep Excel order

            booster_series[booster] = (
                group["value"]
                .to_numpy()
            )


            booster_source[booster] = (
                group["source"]
                .iloc[0]
            )



        print(
            "\nBoosters used:"
        )

        for name in booster_series:

            print(
                f"{name}: "
                f"{len(booster_series[name])} values | "
                f"{booster_source[name]}"
            )



        # =================================================
        # Load EPANET network
        # =================================================

        d = epanet(
            self.network
        )


        # =================================================
        # Chlorine simulation settings
        # =================================================

        d.setQualityType(
            "chem",
            "Chlorine",
            "mg/L"
        )


        bulk = np.array(
            d.getLinkBulkReactionCoeff()
        )

        bulk[:] = -1.5

        d.setLinkBulkReactionCoeff(
            bulk
        )


        wall = np.array(
            d.getLinkWallReactionCoeff()
        )

        wall[:] = -0.5

        d.setLinkWallReactionCoeff(
            wall
        )


        d.setNodeInitialQuality(
            np.zeros(
                d.NodeCount
            )
        )



        # =================================================
        # Insert booster patterns
        # =================================================

        node_ids = d.getNodeNameID()

        booster_indices = {}


        print(
            "\nAdding patterns..."
        )


        for booster, series in booster_series.items():

            try:

                idx = next(
                    i for i, name in enumerate(node_ids)
                    if name == booster
                )


                booster_indices[booster] = idx


                # Set source type

                d.setNodeSourceType(
                    idx,
                    booster_source[booster]
                )


                # Add pattern

                patID = d.addPattern(
                    booster,
                    series
                )


                d.setNodeSourcePatternIndex(
                    idx,
                    patID
                )


                # Activate concentration

                d.setNodeSourceQuality(
                    idx,
                    1
                )


                print(
                    f"{booster}: "
                    f"{booster_source[booster]}, "
                    f"{len(series)} steps"
                )


            except Exception as e:

                print(
                    f"Failed {booster}: {e}"
                )



        # =================================================
        # Run simulation
        # =================================================

        print(
            "\nRunning EPANET..."
        )


        d.runHydraulicAnalysis()


        Q = (
            d.getComputedQualityTimeSeries()
            .NodeQuality
        )



        time_h = (
            np.arange(Q.shape[0])
            *
            self.tq
            /
            3600
        )



        # =================================================
        # Plot chlorine residuals
        # =================================================

        plt.figure(
            figsize=(10,5)
        )


        for i in range(Q.shape[1]):

            plt.plot(
                time_h,
                Q[:,i]
            )


        plt.xlabel(
            "Time (h)"
        )

        plt.ylabel(
            "Residual Cl₂ (mg/L)"
        )

        plt.title(
            "Chlorine Residual at Nodes"
        )

        plt.grid(True)

        plt.tight_layout()


        plt.savefig(
            self.folder / "chlorine_residual_nodes.png",
            dpi=300,
            bbox_inches="tight"
        )


        plt.close()



        # =================================================
        # Threshold analysis
        # =================================================

        max_Q = np.max(
            Q,
            axis=0
        )


        idx = np.where(
            max_Q > threshold
        )[0]


        node_names = d.getNodeNameID()


        threshold_nodes = {}


        print(
            f"\nNodes above {threshold} mg/L:"
        )


        for i in idx:

            t = np.argmax(
                Q[:,i]
            )


            threshold_nodes[node_names[i]] = {
                "max": Q[t,i],
                "time": time_h[t]
            }


            print(
                f"{node_names[i]}: "
                f"{Q[t,i]:.3f} mg/L "
                f"at {time_h[t]:.2f} h"
            )



        d.unload() 

        return {

            "optimized_series":
                optimized_series,

            "booster_series":
                booster_series,

            "booster_source":
                booster_source,

            "chlorine":
                Q,

            "time":
                time_h,

            "threshold_nodes":
                threshold_nodes,

            "booster_indices":
                booster_indices
        }











