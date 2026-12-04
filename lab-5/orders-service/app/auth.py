"""Registration and authentication endpoints."""

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import models, schemas, security
from .database import get_db

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post(
    "/register",
    response_model=schemas.UserOut,
    status_code=status.HTTP_201_CREATED,
)
def register(data: schemas.UserCreate, db: Session = Depends(get_db)):
    """Register a new user."""
    taken = HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Username is already taken.",
    )
    exists = db.scalar(
        select(models.User.id).where(models.User.username == data.username)
    )
    if exists is not None:
        raise taken

    user = models.User(
        username=data.username,
        hashed_password=security.hash_password(data.password),
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:  # concurrent registration of the same name
        db.rollback()
        raise taken
    db.refresh(user)
    return user


@router.post("/login", response_model=schemas.Token)
def login(
    form: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
):
    """Exchange username and password for a JWT access token."""
    user = security.authenticate_user(db, form.username, form.password)
    if user is None or not user.is_active:
        # Identical message for unknown user and wrong password.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return schemas.Token(
        access_token=security.create_access_token(user.username)
    )


@router.get("/me", response_model=schemas.UserOut)
def me(current_user: models.User = Depends(security.get_current_user)):
    """Return the authenticated user."""
    return current_user
