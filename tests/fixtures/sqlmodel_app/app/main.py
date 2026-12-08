import os

from fastapi import Depends, FastAPI
from sqlmodel import Session, SQLModel, create_engine

from app.models import Hero

engine = create_engine(os.environ.get("DATABASE_URL", "sqlite:///./heroes.db"))
SQLModel.metadata.create_all(engine)


def get_session():
    with Session(engine) as session:
        yield session


app: FastAPI = FastAPI()


@app.get("/heroes/{hero_id}")
def read_hero(hero_id: int, session: Session = Depends(get_session)):
    return session.get(Hero, hero_id)
