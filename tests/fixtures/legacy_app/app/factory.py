from fastapi import Depends, FastAPI, HTTPException
from sqlalchemy.orm import Session

from app.db import Base, engine, get_session
from app.models import Note


def create_app() -> FastAPI:
    api = FastAPI(title="Notes")
    Base.metadata.create_all(bind=engine)

    @api.get("/notes/{note_id}")
    def read_note(note_id: int, session: Session = Depends(get_session)):
        note = session.get(Note, note_id)
        if note is None:
            raise HTTPException(status_code=404)
        return {"id": note.id, "title": note.title}

    return api
