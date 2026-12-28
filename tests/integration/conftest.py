import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from support import pg


@pytest.fixture(scope="session")
def owner_url() -> str:
    return pg.owner_url()


@pytest.fixture
def owner_session(owner_url):
    """Сессия владельца схемы: видит все строки, мимо RLS."""
    engine = create_engine(owner_url)
    session = sessionmaker(bind=engine)()
    yield session
    session.rollback()
    session.close()
    engine.dispose()
