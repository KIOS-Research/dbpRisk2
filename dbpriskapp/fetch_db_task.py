# -*- coding: utf-8 -*-

import logging
import os
import traceback
from io import StringIO

import requests
import pandas as pd
import numpy as np

from qgis.PyQt.QtCore import pyqtSignal
from qgis.core import QgsTask

from openpyxl.styles import Font
from openpyxl.utils import get_column_letter


class FetchDbDataTask(QgsTask):
    task_finished = pyqtSignal(object, object)

    def __init__(self, description, plugin_dir, start_date, end_date, env_vars):
        super().__init__(description, QgsTask.Flag.CanCancel)
        self.plugin_dir = plugin_dir
        self.start_date = start_date
        self.end_date = end_date
        self.env_vars = env_vars
        self.result = None
        self.exception = None

    def run(self):
        try:
            parameter_name_list = [
                "FCL", "TOC", "UV254f", "UV254t", "Answer Corrected",
                "Answer Uncorrected", "DOC", "Temperature", "pH", "THM4", "Flow"
            ]
            parameter_type = "Measured value"
            dbtable = "intodbp_ts_data_v4"
            bucket = "IntoDBPdb"
            org = self.env_vars.get("DBP_API_ORG", "").strip() or "KiosCoE"
            url = self.env_vars.get("DBP_API_URL", "").strip()
            token = self.env_vars.get("DBP_API_TOKEN", "").strip()

            if not url or not token:
                raise ValueError("Missing DBP_API_URL or DBP_API_TOKEN in .env")

            # The server certificate is always checked. For a server with a private/self-signed
            # certificate, set DBP_API_CA_BUNDLE in .env to the path of its CA certificate (.pem).
            ca_bundle = self.env_vars.get("DBP_API_CA_BUNDLE", "").strip()
            if ca_bundle and not os.path.isfile(ca_bundle):
                raise ValueError(f"DBP_API_CA_BUNDLE file not found: {ca_bundle}")
            verify = ca_bundle or True

            param_flux = "[" + ", ".join(f'"{p}"' for p in parameter_name_list) + "]"
            query = f'''from(bucket: "{bucket}")
              |> range(start: {self.start_date}, stop: {self.end_date})
              |> filter(fn: (r) => r["_measurement"] == "{dbtable}")
              |> filter(fn: (r) => contains(value: r["ParameterName"], set: {param_flux}))
              |> filter(fn: (r) => r["ParameterType"] == "{parameter_type}")'''

            headers = {
                "Authorization": f"Token {token}",
                "Content-Type": "application/vnd.flux",
                "Accept": "application/csv",
            }

            self.setProgress(5)

            response = requests.post(
                url,
                headers=headers,
                data=query,
                params={"org": org},
                verify=verify,
                timeout=120
            )
            response.raise_for_status()

            if self.isCanceled():
                return False

            data = pd.read_csv(StringIO(response.text), comment="#")
            data = data.sort_values(by="_time").reset_index(drop=True)

            self.setProgress(20)

            sampling_mask = data["SensorName"].astype(str).str.contains("NireasLab", na=False, regex=False)
            sampling_data = data[sampling_mask].copy()
            data = data[~sampling_mask].copy().reset_index(drop=True)

            data["_time"] = pd.to_datetime(data["_time"], utc=True, errors="coerce").dt.tz_convert("Europe/Athens").dt.tz_localize(None)
            sampling_data["_time"] = pd.to_datetime(sampling_data["_time"], utc=True, errors="coerce").dt.tz_convert("Europe/Athens").dt.tz_localize(None)

            reduced_data = data[["_time", "_value", "ParameterName", "SensorLocation", "Parameter"]].copy()
            reduced_data = reduced_data.rename(columns={
                "_time": "time",
                "_value": "value",
                "ParameterName": "parameter",
                "SensorLocation": "sensorlocation"
            })
            reduced_data["units"] = reduced_data["Parameter"].astype(str).str.extract(r"\[([^\]]+)\]", expand=False)
            reduced_data = reduced_data[["time", "value", "parameter", "sensorlocation", "units"]]

            reduced_sampling = sampling_data[["_time", "_value", "ParameterName", "SensorLocation", "Parameter"]].copy()
            reduced_sampling = reduced_sampling.rename(columns={
                "_time": "time",
                "_value": "value",
                "ParameterName": "parameter",
                "SensorLocation": "sensorlocation"
            })
            reduced_sampling["units"] = reduced_sampling["Parameter"].astype(str).str.extract(r"\[([^\]]+)\]", expand=False)
            reduced_sampling = reduced_sampling[["time", "value", "parameter", "sensorlocation", "units"]]

            reduced_data_dedup = reduced_data.drop_duplicates(
                subset=["time", "sensorlocation", "parameter"],
                keep="first"
            ).reset_index(drop=True)

            reduced_sampling_dedup = reduced_sampling.drop_duplicates(
                subset=["time", "sensorlocation", "parameter"],
                keep="first"
            ).reset_index(drop=True)

            dup_removed_count = len(reduced_data) - len(reduced_data_dedup)
            dup_removed_sampling_count = len(reduced_sampling) - len(reduced_sampling_dedup)

            self.setProgress(40)

            def apply_median_filter_matlab(y, N=18, T=20):
                y = np.array(y, dtype=float)
                measurement_fltr = y.copy()
                measurement_fltr[:N] = y[:N]
                outlier_count = 0

                for k_matlab in range(N, len(y) + 1):
                    if self.isCanceled():
                        return None, None

                    k_idx = k_matlab - 1
                    window = y[k_matlab - N:k_matlab]
                    median_val = np.median(window)
                    delta = abs(median_val - y[k_idx])

                    if delta > T:
                        measurement_fltr[k_idx] = median_val
                        outlier_count += 1
                    else:
                        measurement_fltr[k_idx] = y[k_idx]

                return measurement_fltr, outlier_count

            def apply_outlier_detection_per_sensor(df, time_col="time", value_col="value", N=18, T=20):
                df_filtered = df.copy()
                df_filtered[value_col] = df_filtered[value_col].astype(float)
                total_outliers = 0

                groups = list(df_filtered.groupby(["sensorlocation", "parameter"]).groups.keys())
                total_groups = max(len(groups), 1)

                for i, (sensor_loc, param) in enumerate(groups):
                    if self.isCanceled():
                        return None, None

                    mask = (
                        (df_filtered["sensorlocation"] == sensor_loc) &
                        (df_filtered["parameter"] == param)
                    )

                    group_data = df_filtered.loc[mask].sort_values(by=time_col)
                    y = group_data[value_col].values

                    if len(y) < N:
                        continue

                    filtered_values, outlier_count = apply_median_filter_matlab(y, N=N, T=T)
                    if filtered_values is None:
                        return None, None

                    total_outliers += outlier_count

                    for orig_idx, filtered_val in zip(group_data.index.tolist(), filtered_values):
                        df_filtered.loc[orig_idx, value_col] = filtered_val

                    self.setProgress(40 + int((i + 1) * 40 / total_groups))

                return df_filtered, total_outliers

            reduced_data_validated, main_outliers = apply_outlier_detection_per_sensor(
                reduced_data_dedup, N=18, T=20
            )
            if reduced_data_validated is None:
                return False

            reduced_sampling_validated, sampling_outliers = apply_outlier_detection_per_sensor(
                reduced_sampling_dedup, N=18, T=20
            )
            if reduced_sampling_validated is None:
                return False

            tmp_folder = os.path.join(self.plugin_dir, "data", "tmp_data")
            os.makedirs(tmp_folder, exist_ok=True)
            output_xlsx = os.path.join(tmp_folder, "db_fetched_data.xlsx")

            with pd.ExcelWriter(output_xlsx, engine="openpyxl") as writer:
                reduced_data_validated.to_excel(writer, sheet_name="Sheet1", index=False)
                reduced_sampling_validated.to_excel(writer, sheet_name="NireasLab_SamplingData", index=False)

                for sheet_name in ["Sheet1", "NireasLab_SamplingData"]:
                    ws = writer.sheets[sheet_name]
                    ws.auto_filter.ref = ws.dimensions

                    for cell in ws[1]:
                        cell.font = Font(bold=True)

                    for row in ws.iter_rows(min_row=2, max_row=ws.max_row):
                        row[0].number_format = "DD/MM/YYYY HH:MM:SS"

                    for col in ws.columns:
                        max_length = 0
                        col_letter = get_column_letter(col[0].column)
                        for cell in col:
                            try:
                                max_length = max(max_length, len(str(cell.value)))
                            except Exception:
                                logging.getLogger("dbpRisk").debug("Ignored error", exc_info=True)
                        ws.column_dimensions[col_letter].width = min(max_length + 2, 25)

            self.setProgress(100)

            self.result = {
                "output_xlsx": output_xlsx,
                "rows_main": len(reduced_data_validated),
                "rows_sampling": len(reduced_sampling_validated),
                "dup_removed_count": dup_removed_count,
                "dup_removed_sampling_count": dup_removed_sampling_count,
                "main_outliers": main_outliers,
                "sampling_outliers": sampling_outliers,
            }
            return True

        except Exception as e:
            self.exception = e
            stacktrace = traceback.format_exc()
            print(stacktrace)
            return False

    def finished(self, result):
        self.task_finished.emit(self.result, self.exception)