import itertools
import pandas as pd
import psycopg2
from tqdm import tqdm

from vcomm_common.aws.utils import get_aws_secret
from vcomm_common.logger import setup_logger

# Names for the secrets in the AWS Secrets Manager - Contain access details for the database engines
DATABASE_SECRET_MANAGER_PROPERTIES = {
    'app': {
        'secret_name': 'prod/pg-instance',
        'region': 'us-east-1'
    },
    # Legacy will be deprecated when the db is migrated to the new instance
    'app_legacy': {
        'secret_name': 'rds-prod-app-user',
        'region': 'us-east-1'
    },
    'stg': {
        'secret_name': 'rds-stg-app-user',
        'region': 'us-east-1'
    },
    'research': {
        'secret_name': 'research/database',
        'region': 'us-east-1'
    },
    'forecast': {
        'secret_name': 'forecast/database',
        'region': 'us-east-1'
    }

}


class DatabaseAPI:
    """
    A wrapper for interacting with PostgreSQL databases using psycopg2.

    This class provides methods to establish a database connection, execute queries,
    fetch results as a DataFrame, and perform bulk inserts with chunking support.

    Attributes:
        MAX_INSERT_CHUNK_SIZE (int): Maximum number of records per bulk insert chunk.
        DATABASE_NAMES (dict): Mapping of database names to their respective identifiers.

    Methods:
        get_connection(): Establishes and returns a database connection.
        test_connection(): Tests the database connection and prints connection details.
        run_query(query, data=None): Executes a SQL query and returns results.
        get_query_df(query): Executes a query and returns results as a pandas DataFrame.
        chunk(it, size): Splits an iterable into chunks of a specified size.
        insert_bulk(table, columns, records): Inserts multiple records into a table in chunks.
    """
    MAX_INSERT_CHUNK_SIZE = 100
    DATABASE_NAMES = {
        'app': 'di-app',
        'stg': 'di-app',
        'app_legacy': 'di-app',
        'research': 'research',
        'forecast': 'postgres'
    }

    def __init__(self, db_name, use_aws: bool = False):
        self.logger = setup_logger(self.__class__.__name__)
        self.db_name = db_name
        if not use_aws:
            import os
            import dotenv
            dotenv.load_dotenv()
            self.host = os.getenv("DB_HOST")
            self.user = os.getenv("DB_USER")
            self.password = os.getenv("DB_PASSWORD")
            self.database = os.getenv("DB_NAME")
            self.port = int(os.getenv("DB_PORT"))
            self.use_aws = False
        else:
            self.secret_properties = DATABASE_SECRET_MANAGER_PROPERTIES[db_name]
            self.database_properties = get_aws_secret(self.secret_properties['secret_name'],
                                                      self.secret_properties['region'])
            self.user = self.database_properties['username']
            self.host = self.database_properties['host']
            self.password = self.database_properties['password']
            self.database = self.DATABASE_NAMES[db_name]
            self.port = int(self.database_properties.get('port', 5432))
            self.use_aws = True

        self.test_connection()

    def get_connection(self):
        conn = psycopg2.connect(
            host=self.host,
            database=self.database,
            user=self.user,
            password=self.password,
            port=self.port)
        return conn

    def test_connection(self):
        conn = self.get_connection()
        try:
            with conn:
                with conn.cursor() as curs:
                    if self.use_aws:
                        self.logger.info(f"Database connection successful\n"
                                         f"Name: {self.db_name}\n"
                                         f"Database: {self.database}\n"
                                         f"Region: {self.secret_properties['region']}")
                    else:
                        self.logger.info(f"Database connection successful\n"
                                         f"Name: {self.db_name}\n"
                                         f"Database: {self.database}\n"
                                         f"Host: {self.host}")

        finally:
            conn.close()

    def run_query(self, query: str, params: dict = None):
        """
        Execute a SQL query safely with optional parameters.

        Args:
            query (str): SQL query with placeholders (e.g., %s or %(param_name)s)
            params (dict, optional): Parameters for the query {param_name: param_value}

        Returns:
            tuple: (records, column_names)
        """
        
        # Log SQL query execution
        if params:
            self.logger.info(f"Executing SQL with params: {params}")
            self.logger.debug(f"SQL Query:\n{query}")
        else:
            self.logger.info(f"Executing SQL")
            self.logger.debug(f"SQL Query:\n{query}")

        conn = self.get_connection()
        try:
            with conn:
                with conn.cursor() as curs:
                    # Execute query with parameters
                    if params:
                        curs.execute(query, params)
                    else:
                        curs.execute(query)

                    # Try fetching results (if any)
                    try:
                        records = curs.fetchall()
                        column_names = [desc[0] for desc in curs.description]
                        self.logger.info(f"SQL returned {len(records)} rows, {len(column_names)} columns")
                    except:
                        records = []
                        column_names = []
                        self.logger.info("SQL query executed (no results returned)")

        finally:
            conn.close()

        return records, column_names

    def get_query_df(self, query: str, params: dict = None) -> pd.DataFrame:
        records, column_names = self.run_query(query, params)
        df = pd.DataFrame(records, columns=column_names)
        return df

    @staticmethod
    def _chunk(it, size):
        it = iter(it)
        return iter(lambda: tuple(itertools.islice(it, size)), ())

    def insert_bulk(self, table, columns, records):
        if isinstance(columns, list) or isinstance(columns, tuple):
            columns = ', '.join(columns)
        if type(records) is not list:
            raise ValueError("Records should be a list of tuples.")
        if type(records[0]) is not tuple:
            records = [tuple(r) for r in records]
        res, _ = self.run_query("SELECT count(*) from {}".format(table))
        if len(records) > self.MAX_INSERT_CHUNK_SIZE:
            records = list(self._chunk(records, self.MAX_INSERT_CHUNK_SIZE))
        else:
            records = [records]

        inserted_records = []
        for record_chunk in tqdm(records, desc='Uploading record chunks'):
            records_template = ','.join(['%s'] * len(record_chunk))
            insert_query = f'INSERT INTO {table} ({columns}) VALUES {records_template} ON CONFLICT DO NOTHING RETURNING *'
            query_result, _ = self.run_query(insert_query, tuple(record_chunk))
            if query_result is not None:
                inserted_records.extend(query_result)

        res, _ = self.run_query("SELECT count(*) from {}".format(table))


if __name__ == '__main__':
    db = DatabaseAPI('stg')
    query = 'SELECT * FROM "Inf" LIMIT 5'
    df = db.get_query_df(query)
    print(df)
    print('\nDone')
