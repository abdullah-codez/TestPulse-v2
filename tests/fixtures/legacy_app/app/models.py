from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, func

from app.db import Base


class TimestampMixin:
    created_at = Column(DateTime, server_default=func.now())


class Record(Base):
    __abstract__ = True
    id = Column(Integer, primary_key=True)


class Author(Record, TimestampMixin):
    __tablename__ = "authors"
    email = Column(String(120), unique=True, nullable=False)


class Note(Record):
    __tablename__ = "notes"
    title = Column(String(200), nullable=False)
    author_id = Column(Integer, ForeignKey("authors.id"), nullable=False)
