import pymysql
import pytz
import sqlalchemy
from fastapi import HTTPException, Security
from fastapi.security.api_key import APIKeyHeader
from google.cloud.sql.connector import Connector, IPTypes
import firebase_admin
from firebase_admin import credentials

instance_connection_name = "attendance-tracking-nnd:asia-south2:ats"
db_user = "ats"
db_pass = "Ats@pilot123"
db_name = "ats_db_testing"
ip_type = IPTypes.PUBLIC

# Configuration for API Key
API_KEY = "ats-secret-api-key"
API_KEY_NAME = "X-access-token"
api_key_header = APIKeyHeader(name=API_KEY_NAME, auto_error=False)

# Configuration
INSTANCE_CONNECTION_NAME = instance_connection_name
DB_USER = db_user
DB_PASS = db_pass
DB_NAME = db_name
ip_type = IPTypes.PUBLIC

# Initialize Cloud SQL Connector once
connector = Connector()

def connect_with_connector() -> pymysql.connections.Connection:
    conn: pymysql.connections.Connection = connector.connect(
        instance_connection_name,
        "pymysql",
        user=DB_USER,
        password=DB_PASS,
        db=DB_NAME,
        ip_type=IPTypes.PUBLIC
    )
    return conn

# Connect to the database
def create_optimized_engine() -> sqlalchemy.engine.base.Engine:
    return sqlalchemy.create_engine(
        "mysql+pymysql://",
        creator=connect_with_connector,
        # --- POOL TUNING ---
        # Base number of connections to keep open
        pool_size=10, 
        # Number of extra connections to allow during traffic spikes
        max_overflow=20, 
        # How long to wait for a connection from the pool before failing
        pool_timeout=30, 
        # Recycle connections before the DB drops them (MySQL default is 8h)
        pool_recycle=1800,
        # Check if connection is alive before using it (prevents "Server has gone away")
        pool_pre_ping=True 
    )

# Use a single global engine instance
engine = create_optimized_engine()

def connect_with_strict_connector() -> pymysql.connections.Connection:
    return connector.connect(
        instance_connection_name,
        "pymysql",
        user=DB_USER,
        password=DB_PASS,
        db=DB_NAME,
        ip_type=IPTypes.PUBLIC,
        read_timeout=1,  #configure later probs
        write_timeout=1  #configure later probs
    )

def create_strict_engine() -> sqlalchemy.engine.base.Engine:
    return sqlalchemy.create_engine(
        "mysql+pymysql://",
        creator=connect_with_strict_connector,
        pool_size=5, 
        max_overflow=10, 
        pool_timeout=5, 
        pool_recycle=1800,
        pool_pre_ping=True 
    )

strict_engine = create_strict_engine()

# TIMEZONES
ist_timezone = pytz.timezone('Asia/Kolkata')

async def get_api_key(api_key_header: str = Security(api_key_header)):
    if api_key_header == API_KEY:
        return api_key_header
    else:
        raise HTTPException(status_code=403, detail="Could not validate credentials")

cred = credentials.ApplicationDefault()
firebase_admin.initialize_app(cred, {'projectId': 'project-331083a5-d3a3-42fa-ab2',}, name='ats')

