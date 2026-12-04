from sqlalchemy import select
from sqlalchemy.orm import Session

from . import models, schemas


def create_order(
    db: Session,
    data: schemas.OrderCreate,
) -> models.Order:
    """Persist a new order with status ``pending`` and no price."""
    order = models.Order(
        **data.model_dump(),
        status="pending",
        predicted_price=None,
    )

    db.add(order)
    db.commit()
    db.refresh(order)

    return order


def create_orders(
    db: Session,
    items: list[schemas.OrderCreate],
) -> list[models.Order]:
    """Persist several pending orders in one transaction."""
    orders = [
        models.Order(
            **item.model_dump(),
            status="pending",
            predicted_price=None,
        )
        for item in items
    ]

    db.add_all(orders)
    db.commit()

    return orders


def get_order(db: Session, oid: int) -> models.Order | None:
    """Retrieve an order by its ID."""
    return db.get(models.Order, oid)


def list_orders(
    db: Session,
    limit: int = 20,
    offset: int = 0,
) -> list[models.Order]:
    """Return orders sorted by ID in descending order."""
    return list(
        db.scalars(
            select(models.Order)
            .order_by(models.Order.id.desc())
            .limit(limit)
            .offset(offset)
        )
    )


def update_order(
    db: Session,
    order: models.Order,
    data: schemas.OrderUpdate,
    reprice: bool = False,
) -> models.Order:
    """Update the provided fields of an existing order.

    When ``reprice`` is true the order goes back to ``pending`` and the
    stale price is cleared; a deferred task will compute a new one.
    """
    for key, value in data.model_dump(exclude_unset=True).items():
        setattr(order, key, value)

    if reprice:
        order.status = "pending"
        order.predicted_price = None
        order.model_version = None

    db.commit()
    db.refresh(order)

    return order


def delete_order(db: Session, order: models.Order) -> None:
    """Delete an existing order from the database."""
    db.delete(order)
    db.commit()
