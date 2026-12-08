from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Item

app = FastAPI()


class ItemIn(BaseModel):
    name: str
    price_cents: int
    stock: int = 0


@app.get("/items/{item_id}")
def get_item(item_id: int, db: Session = Depends(get_db)):
    item = db.get(Item, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="not found")
    return {"id": item.id, "name": item.name, "price_cents": item.price_cents, "stock": item.stock}


@app.post("/items", status_code=201)
def create_item(body: ItemIn, db: Session = Depends(get_db)):
    item = Item(**body.model_dump())
    db.add(item)
    db.commit()
    return {"id": item.id}
