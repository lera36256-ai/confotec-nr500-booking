import os
import secrets
import hashlib
from io import BytesIO
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment
from datetime import date, datetime, time
from typing import Optional

from fastapi import FastAPI, HTTPException, Header
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import Date, Integer, String, Text, Time, and_, create_engine, select, inspect, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./bookings.db")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "change-me")

if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+psycopg://", 1)
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg://", 1)

connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(DATABASE_URL, connect_args=connect_args, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine)

class Base(DeclarativeBase):
    pass

class Booking(Base):
    __tablename__ = "bookings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    full_name: Mapped[str] = mapped_column(String(200))
    department: Mapped[str] = mapped_column(String(200), default="")
    work_format: Mapped[str] = mapped_column(String(80), default="", server_default="")
    contact: Mapped[str] = mapped_column(String(200), default="")
    booking_date: Mapped[date] = mapped_column(Date, index=True)
    start_time: Mapped[time] = mapped_column(Time)
    end_time: Mapped[time] = mapped_column(Time)
    sample_info: Mapped[str] = mapped_column(Text, default="")
    comment: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[str] = mapped_column(String(40), default=lambda: datetime.now().isoformat(timespec="seconds"))

class BookingAccess(Base):
    __tablename__ = "booking_access"
    booking_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64))

Base.metadata.create_all(engine)
# Preserve existing bookings when upgrading the database.
with engine.begin() as connection:
    if "work_format" not in {c["name"] for c in inspect(connection).get_columns("bookings")}:
        connection.execute(text("ALTER TABLE bookings ADD COLUMN work_format VARCHAR(80) NOT NULL DEFAULT ''"))
app = FastAPI(title="Confotec NR500 Booking")

class BookingIn(BaseModel):
    full_name: str = Field(min_length=2, max_length=200)
    department: str = Field(default="", max_length=200)
    work_format: str = Field(default="", max_length=80)
    contact: str = Field(default="", max_length=200)
    booking_date: date
    start_time: str
    end_time: str
    sample_info: str = Field(default="", max_length=1000)
    comment: str = Field(default="", max_length=2000)

def validate_required_fields(payload: BookingIn):
    if len(payload.full_name.strip()) < 2 or not payload.department.strip() or not payload.contact.strip():
        raise HTTPException(status_code=400, detail="Заполните поля со * 🥺: оператор, подразделение и контакт")
    if payload.work_format not in {"Грант", "Договор", "Государственное задание"}:
        raise HTTPException(status_code=400, detail="Выберите формат работ * 🥺")

def parse_time(value: str) -> time:
    try:
        return datetime.strptime(value, "%H:%M").time()
    except ValueError:
        raise HTTPException(status_code=400, detail="Неверный формат времени")

def serialize(b: Booking):
    return {
        "id": b.id,
        "full_name": b.full_name,
        "department": b.department,
        "contact": b.contact,
        "work_format": b.work_format,
        "booking_date": b.booking_date.isoformat(),
        "start_time": b.start_time.strftime("%H:%M"),
        "end_time": b.end_time.strftime("%H:%M"),
        "sample_info": b.sample_info,
        "comment": b.comment,
        "created_at": b.created_at,
    }

def verify_admin(x_admin_password: Optional[str]):
    if not x_admin_password or x_admin_password != ADMIN_PASSWORD:
        raise HTTPException(status_code=401, detail="Неверный пароль администратора")

@app.get("/")
def index():
    return FileResponse("static/index.html")

@app.get("/api/health")
def health():
    return {"ok": True}

@app.get("/api/bookings")
def list_bookings(year: Optional[int] = None, month: Optional[int] = None):
    with SessionLocal() as db:
        stmt = select(Booking)
        if year and month:
            if month == 12:
                start = date(year, 12, 1)
                end = date(year + 1, 1, 1)
            else:
                start = date(year, month, 1)
                end = date(year, month + 1, 1)
            stmt = stmt.where(and_(Booking.booking_date >= start, Booking.booking_date < end))
        stmt = stmt.order_by(Booking.booking_date, Booking.start_time)
        return [serialize(x) for x in db.scalars(stmt).all()]

@app.post("/api/bookings")
def create_booking(payload: BookingIn):
    validate_required_fields(payload)
    start = parse_time(payload.start_time)
    end = parse_time(payload.end_time)
    if end <= start:
        raise HTTPException(status_code=400, detail="Время окончания должно быть позже времени начала")

    with SessionLocal() as db:
        conflict = db.scalar(
            select(Booking).where(
                and_(
                    Booking.booking_date == payload.booking_date,
                    Booking.start_time < end,
                    Booking.end_time > start,
                )
            )
        )
        if conflict:
            raise HTTPException(status_code=409, detail="Это время уже занято")

        booking = Booking(
            full_name=payload.full_name.strip(),
            department=payload.department.strip(),
            contact=payload.contact.strip(),
            work_format=payload.work_format,
            booking_date=payload.booking_date,
            start_time=start,
            end_time=end,
            sample_info=payload.sample_info.strip(),
            comment=payload.comment.strip(),
        )
        db.add(booking)
        db.flush()
        token = secrets.token_urlsafe(32)
        db.add(BookingAccess(booking_id=booking.id, token_hash=hashlib.sha256(token.encode()).hexdigest()))
        db.commit()
        db.refresh(booking)
        return {**serialize(booking), "edit_token": token}

@app.delete("/api/bookings/{booking_id}")
def delete_booking(booking_id: int, x_admin_password: Optional[str] = Header(default=None),
                   x_edit_token: Optional[str] = Header(default=None)):
    with SessionLocal() as db:
        verify_editor(db, booking_id, x_edit_token, x_admin_password)
        booking = db.get(Booking, booking_id)
        if not booking:
            raise HTTPException(status_code=404, detail="Запись не найдена")
        access = db.get(BookingAccess, booking_id)
        if access:
            db.delete(access)
        db.delete(booking)
        db.commit()
    return {"ok": True}


def verify_editor(db, booking_id, token, admin):
    if admin and secrets.compare_digest(admin, ADMIN_PASSWORD):
        return
    access = db.get(BookingAccess, booking_id)
    if not token or not access or not secrets.compare_digest(
        access.token_hash, hashlib.sha256(token.encode()).hexdigest()
    ):
        raise HTTPException(status_code=403, detail="Для изменения нужна личная ссылка или доступ администратора")

@app.get("/api/bookings/{booking_id}/edit")
def get_edit_booking(booking_id: int, x_edit_token: Optional[str] = Header(default=None),
                     x_admin_password: Optional[str] = Header(default=None)):
    with SessionLocal() as db:
        verify_editor(db, booking_id, x_edit_token, x_admin_password)
        booking = db.get(Booking, booking_id)
        if not booking:
            raise HTTPException(status_code=404, detail="Запись не найдена")
        return serialize(booking)

@app.put("/api/bookings/{booking_id}")
def update_booking(booking_id: int, payload: BookingIn,
                   x_edit_token: Optional[str] = Header(default=None),
                   x_admin_password: Optional[str] = Header(default=None)):
    with SessionLocal() as db:
        verify_editor(db, booking_id, x_edit_token, x_admin_password)
        booking = db.get(Booking, booking_id)
        if not booking:
            raise HTTPException(status_code=404, detail="Запись не найдена")
        validate_required_fields(payload)
        start, end = parse_time(payload.start_time), parse_time(payload.end_time)
        if end <= start:
            raise HTTPException(status_code=400, detail="Время окончания должно быть позже времени начала")
        if len(payload.full_name.strip()) < 2:
            raise HTTPException(status_code=400, detail="Укажите ФИО")
        conflict = db.scalar(select(Booking).where(
            Booking.id != booking_id, Booking.booking_date == payload.booking_date,
            Booking.start_time < end, Booking.end_time > start))
        if conflict:
            raise HTTPException(status_code=409, detail="Это время уже занято")
        for field in ("full_name", "department", "contact", "work_format", "sample_info", "comment"):
            setattr(booking, field, getattr(payload, field).strip())
        booking.booking_date = payload.booking_date
        booking.start_time, booking.end_time = start, end
        db.commit()
        db.refresh(booking)
        return serialize(booking)


@app.get("/api/export.xlsx")
def export_bookings(x_admin_password: Optional[str] = Header(default=None)):
    verify_admin(x_admin_password)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Все записи"
    sheet.append(["ID", "Дата измерений", "Начало", "Окончание", "Оператор / ФИО",
                  "Подразделение / лаборатория", "Контакт", "Формат работ",
                  "Информация об образцах", "Комментарий", "Дата создания записи"])
    with SessionLocal() as db:
        for b in db.scalars(select(Booking).order_by(Booking.booking_date, Booking.start_time, Booking.id)):
            sheet.append([b.id, b.booking_date, b.start_time, b.end_time, b.full_name,
                          b.department, b.contact, b.work_format, b.sample_info, b.comment, b.created_at])
            # User-entered text must remain literal, never an Excel formula.
            for cell in sheet[sheet.max_row]:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
                cell.alignment = Alignment(vertical="top", wrap_text=True)
            sheet.cell(sheet.max_row, 2).number_format = "DD.MM.YYYY"
            for col in (3, 4):
                sheet.cell(sheet.max_row, col).number_format = "HH:MM"
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="40335C")
        cell.fill = PatternFill("solid", fgColor="EAE3F5")
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    for col, width in zip("ABCDEFGHIJK", [9, 18, 12, 12, 36, 55, 30, 26, 45, 50, 25]):
        sheet.column_dimensions[col].width = width
    sheet.row_dimensions[1].height = 32
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    output = BytesIO()
    workbook.save(output)
    return Response(content=output.getvalue(),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="raman-bookings.xlsx"',
                             "Cache-Control": "no-store"})
