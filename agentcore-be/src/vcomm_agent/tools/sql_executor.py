from typing import Dict, Any

import pandas as pd
from vcomm_common.database import DatabaseAPI
from vcomm_common.logger import setup_logger
import time


class SqlExecutor:
    def __init__(self, db_api: DatabaseAPI, default_timeout_ms: int = 5000):
        self.logger = setup_logger(self.__class__.__name__)
        self.db_api = db_api
        self.default_timeout_ms = default_timeout_ms

    def generate_table_string(self, raw_data: list) -> str:
        if not raw_data:
            return "No data returned."

        output = []

        if isinstance(raw_data, list) and len(raw_data) > 0:
            # Get all unique keys from the data
            all_keys = set()
            for item in raw_data:
                all_keys.update(item.keys())

            keys = sorted(all_keys)

            # Calculate column widths
            col_widths = {}
            for key in keys:
                # Start with header width
                col_widths[key] = len(key)
                # Check all values for this key
                for item in raw_data:
                    value_len = len(str(item.get(key, "")))
                    col_widths[key] = max(col_widths[key], value_len)

            # Create table header with padding
            header = "| " + " | ".join(key.ljust(col_widths[key]) for key in keys) + " |"
            separator = "|" + "|".join(["-" * (col_widths[key] + 2) for key in keys]) + "|"

            output.append(header)
            output.append(separator)

            # Create table rows with padding
            for item in raw_data:
                row_values = [str(item.get(key, "")).ljust(col_widths[key]) for key in keys]
                row = "| " + " | ".join(row_values) + " |"
                output.append(row)

        # Start with a newline
        table_string = "\n" + "\n".join(output)
        return table_string

    def compute_data_stats(self, df: pd.DataFrame) -> Dict[str, Any]:
        # Compute basic statistics for numeric columns
        df_stats = {}
        if df.empty:
            return df_stats
        for col in df.columns:
            # skip idInf or similar columns
            if 'id' in col.lower() or 'count' in col.lower():
                continue
            col_data = df[col].dropna()
            if col_data.empty:
                continue
            # if column is not numeric, skip
            if pd.api.types.is_numeric_dtype(col_data):
                # Convert data to int if all values are integers
                if col_data.dropna().apply(lambda x: isinstance(x, (int, float)) and float(x).is_integer()).all():
                    col_data = col_data.astype('int')
                else:
                    col_data = col_data.astype('float')
                df_stats[col] = {
                    'type': str(col_data.dtype),
                    'mean': float(col_data.mean()),  # Convert to Python float
                    'median': float(col_data.median()),  # Convert to Python float
                    'min': int(col_data.min()) if pd.api.types.is_integer_dtype(col_data) else float(
                        col_data.min()),
                    'max': int(col_data.max()) if pd.api.types.is_integer_dtype(col_data) else float(
                        col_data.max()),
                    'std': float(col_data.std()),  # Convert to Python float
                    'samples': int(len(col_data)),  # Convert to Python int
                }
            elif pd.api.types.is_categorical_dtype(col_data) or pd.api.types.is_object_dtype(col_data):
                value_counts = col_data.value_counts().to_dict()
                df_stats[col] = {
                    'type': str(col_data.dtype),
                    'value_counts': {str(k): int(v) for k, v in value_counts.items()},  # Convert values
                    'unique_values': int(len(value_counts)),
                    'samples': int(len(col_data)),
                }
            elif pd.api.types.is_datetime64_any_dtype(col_data):
                df_stats[col] = {
                    'type': str(col_data.dtype),
                    'min': str(col_data.min()),  # Convert to string
                    'max': str(col_data.max()),  # Convert to string
                    'samples': int(len(col_data)),
                }
            elif pd.api.types.is_bool_dtype(col_data):
                value_counts = col_data.value_counts().to_dict()
                df_stats[col] = {
                    'type': str(col_data.dtype),
                    'value_counts': {str(k): int(v) for k, v in value_counts.items()},
                    'samples': int(len(col_data)),
                }
            elif pd.api.types.is_timedelta64_dtype(col_data):
                df_stats[col] = {
                    'type': str(col_data.dtype),
                    'min': str(col_data.min()),  # Convert to string
                    'max': str(col_data.max()),  # Convert to string
                    'samples': int(len(col_data)),
                }
            else:
                # Unsupported type, skip
                continue
        return df_stats

    def execute(self, sql_template: str, params: Dict[str, Any], max_rows: int = 1000) -> Dict[str, Any]:
        """
        Use parameterized execution. Example uses simple replacement only for idea —
        adapt to your DBAPI param style (psycopg2 uses %s or named %({})s).
        """
        self.logger.info(f"Executing SQL query with max_rows={max_rows}")
        self.logger.info(f"SQL Template:\n{sql_template}")
        self.logger.info(f"Parameters: {params}")
        
        start = time.time()
        try:
            df = self.db_api.get_query_df(sql_template, params=params)
            duration = (time.time() - start) * 1000
            
            self.logger.info(f"SQL execution completed in {duration:.2f}ms, returned {len(df)} rows")
            
            data_dict = df.to_dict(orient='records')
            if len(data_dict) > max_rows:
                self.logger.info(f"Truncating results from {len(data_dict)} to {max_rows} rows")
                data_dict = data_dict[:max_rows]

            df_stats = self.compute_data_stats(df)
            table_string = self.generate_table_string(data_dict)

            answer = {
                "status": "ok",
                "total_sample_count": len(data_dict),
                "table_string": table_string,
                "column_stats": df_stats,
                "execution_time_ms": duration
            }
        except Exception as e:
            duration = (time.time() - start) * 1000
            self.logger.error(f"SQL execution failed after {duration:.2f}ms: {str(e)}")
            answer = {
                "status": "error",
                "error_message": str(e),
                'total_sample_count': 0,
                'table_string': '',
                'column_stats': {},
                "execution_time_ms": duration
            }
        return answer


if __name__ == '__main__':
    db_api = DatabaseAPI(db_name="app")
    query = f"""
    SELECT DISTINCT attributes_definitions.name AS attribute_name, attributes_definitions.data_type AS attribute_description
    FROM "Inf"
             JOIN asset_attributes_values ON "Inf"."idInf" = asset_attributes_values.asset_id
             JOIN attributes_definitions ON asset_attributes_values.attribute_id = attributes_definitions.attribute_id
    WHERE "Inf".company = %(company)s
    ORDER BY attributes_definitions.name
    """

    params = {'company': 'Chippewa_WI'}
    sql_executor = SqlExecutor(db_api=db_api)
    result = sql_executor.execute(sql_template=query, params=params, max_rows=1000)
    print(result)
