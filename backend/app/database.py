import os
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, declarative_base

DATABASE_URL = os.environ.get(
    "DATABASE_URL", "postgresql+psycopg://doors:changeme@localhost:5432/doors"
)
if ":changeme@" in DATABASE_URL:
    # Same fail-loud-at-startup treatment as ADMIN_API_KEY/PROVISION_KEY
    # (see auth.py/provision.py) - a misconfigured .env should refuse to
    # start rather than silently run Postgres on a well-known password.
    raise RuntimeError(
        "POSTGRES_PASSWORD is not set to a real value (DATABASE_URL still has "
        "the 'changeme' placeholder) - set a real secret in .env before "
        "starting the backend."
    )

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
