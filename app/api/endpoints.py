from typing import Annotated  # Annotated[тип, метаданные] — так FastAPI описывает зависимости

from fastapi import APIRouter, Depends, HTTPException, Response, status  # status — константы HTTP-кодов
from sqlalchemy import select  # построитель SELECT-запросов
from sqlalchemy.exc import IntegrityError  # ошибка нарушения unique/foreign key
from sqlalchemy.ext.asyncio import AsyncSession  # тип сессии для аннотаций

from app.api.schemas import (  # схемы запросов и ответов
    KeywordCreate,
    KeywordRead,
    SourceCreate,
    SourceRead,
    SourceUpdate,
    normalize_source_url,
)
from app.models import Keyword, Source, SourceType, get_session  # ORM-модели и зависимость-сессия

router = APIRouter(prefix="/api")  # группа эндпоинтов; prefix добавится ко всем путям ниже

SessionDep = Annotated[AsyncSession, Depends(get_session)]  # «параметр-сессия»: FastAPI вызовет get_session сам


async def _commit_or_409(session: AsyncSession, detail: str) -> None:
    """Коммит с понятной ошибкой вместо 500, если нарушен unique-индекс."""
    try:
        await session.commit()  # записать изменения в БД
    except IntegrityError:  # дубль url источника или слова
        await session.rollback()  # откатить транзакцию, сессия снова пригодна
        raise HTTPException(status.HTTP_409_CONFLICT, detail)  # 409 Conflict + текст ошибки клиенту


# ================================================================ sources

async def _get_source(session: AsyncSession, source_id: int) -> Source:
    source = await session.get(Source, source_id)  # поиск по первичному ключу; None, если нет
    if source is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Источник не найден")  # HTTPException прерывает обработку запроса
    return source


@router.get(  # GET /api/sources/
    "/sources/",
    response_model=list[SourceRead],  # схема ответа: лишние поля отрежутся, в Swagger появится пример
    tags=["sources"],                 # группа в Swagger
)
async def list_sources(
    session: SessionDep,           # сессия БД из зависимости
    type: SourceType | None = None,  # ?type=site|tg — необязательный query-параметр
    enabled: bool | None = None,     # ?enabled=true|false
):
    """Список источников с фильтрами по типу и активности."""
    stmt = select(Source).order_by(Source.id)  # SELECT * FROM sources ORDER BY id
    if type is not None:  # фильтр добавляем, только если параметр передан
        stmt = stmt.where(Source.type == type)  # ... WHERE type = :type
    if enabled is not None:
        stmt = stmt.where(Source.enabled == enabled)
    return (await session.scalars(stmt)).all()  # scalars — объекты Source, а не строки-кортежи


@router.post(
    "/sources/",
    response_model=SourceRead,
    status_code=status.HTTP_201_CREATED,  # 201 Created вместо 200 по умолчанию
    tags=["sources"],
)
async def create_source(data: SourceCreate, session: SessionDep):  # data — JSON-тело, уже проверенное Pydantic
    """Добавить сайт или Telegram-канал."""
    source = Source(**data.model_dump())  # model_dump() -> dict; ** раскладывает его в аргументы модели
    session.add(source)  # пометить объект к вставке (INSERT будет при commit)
    await _commit_or_409(session, "Источник с таким url уже существует")
    return source  # после commit у объекта есть id; FastAPI превратит его в SourceRead


@router.get("/sources/{source_id}", response_model=SourceRead, tags=["sources"])  # {source_id} — параметр пути
async def get_source(source_id: int, session: SessionDep):  # int: /sources/abc -> 422 автоматически
    return await _get_source(session, source_id)


@router.patch("/sources/{source_id}", response_model=SourceRead, tags=["sources"])  # PATCH — частичное изменение
async def update_source(source_id: int, data: SourceUpdate, session: SessionDep):
    """Частичное обновление: например, {"enabled": false} выключает источник."""
    source = await _get_source(session, source_id)
    changes = data.model_dump(
        exclude_unset=True,  # только поля, которые клиент реально прислал
        exclude_none=True,   # {"name": null} не затирает поле в NULL
    )
    for field, value in changes.items():  # пройтись по присланным полям
        setattr(source, field, value)  # source.<field> = value

    # тип и url проверяем вместе: могли прислать только одно из двух
    if {"type", "url"} & changes.keys():  # пересечение множеств: изменили type или url
        try:
            source.url = normalize_source_url(source.type, source.url)  # та же нормализация, что при создании
        except ValueError as e:  # невалидный адрес для этого типа
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e))  # изменения не сохранятся: commit не было

    await _commit_or_409(session, "Источник с таким url уже существует")
    return source


@router.delete(
    "/sources/{source_id}",
    status_code=status.HTTP_204_NO_CONTENT,  # 204 — успех без тела ответа
    tags=["sources"],
)
async def delete_source(source_id: int, session: SessionDep):
    source = await _get_source(session, source_id)
    await session.delete(source)  # пометить к удалению
    await session.commit()  # DELETE FROM sources WHERE id = ...
    return Response(status_code=status.HTTP_204_NO_CONTENT)  # пустой ответ


# ================================================================ keywords

async def _get_keyword(session: AsyncSession, keyword_id: int) -> Keyword:
    keyword = await session.get(Keyword, keyword_id)  # None, если нет
    if keyword is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Ключевое слово не найдено")
    return keyword


@router.get("/keywords/", response_model=list[KeywordRead], tags=["keywords"])
async def list_keywords(session: SessionDep):
    return (await session.scalars(select(Keyword).order_by(Keyword.word))).all()  # по алфавиту


@router.post(
    "/keywords/",
    response_model=KeywordRead,
    status_code=status.HTTP_201_CREATED,
    tags=["keywords"],
)
async def create_keyword(data: KeywordCreate, session: SessionDep):  # слово уже в нижнем регистре (валидатор схемы)
    keyword = Keyword(word=data.word)  # новый ORM-объект
    session.add(keyword)
    await _commit_or_409(session, f"Слово «{data.word}» уже есть")  # unique на word -> 409
    return keyword


@router.patch("/keywords/{keyword_id}", response_model=KeywordRead, tags=["keywords"])
async def update_keyword(keyword_id: int, data: KeywordCreate, session: SessionDep):  # у слова одно поле — схема та же
    keyword = await _get_keyword(session, keyword_id)
    keyword.word = data.word  # изменение атрибута -> UPDATE при commit
    await _commit_or_409(session, f"Слово «{data.word}» уже есть")
    return keyword


@router.delete(
    "/keywords/{keyword_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["keywords"],
)
async def delete_keyword(keyword_id: int, session: SessionDep):
    keyword = await _get_keyword(session, keyword_id)
    await session.delete(keyword)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)