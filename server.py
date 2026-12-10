import asyncio
import logging
import time
from pathlib import Path
from typing import Literal

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from bitrix_bot import install_bitrix_bot_api
from chat_api import install_chat_api
from llm import AIAnalyst
from logging_setup import AccessLogMiddleware, configure_logging
from winnum_plan import SHIFT_BASIS
from winnum_service import WinnumService, process_winnum_query


configure_logging()
logger = logging.getLogger(__name__)

app = FastAPI(title="Производственный аналитик")
BASE_DIR = Path(__file__).resolve().parent
SHIFT_DURATION = 720
winnum = WinnumService()
llm = AIAnalyst()


class QueryTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=4000)


class QueryRequest(BaseModel):
    query: str
    shift_duration: int = SHIFT_DURATION
    history: list[QueryTurn] = Field(default_factory=list, max_length=6)


def process_query(query, history=None):
    return process_winnum_query(winnum, query, llm, history)


@app.get("/ping")
async def ping():
    return {"status": "ok"}


@app.post("/api/analyze2")
async def analyze2(request: QueryRequest):
    if request.shift_duration != SHIFT_DURATION:
        raise HTTPException(422, f"Длительность смены Winnum — {SHIFT_DURATION} минут. {SHIFT_BASIS}.")

    started = time.monotonic()
    logger.info("Получен запрос аналитики")
    answer, result = await asyncio.to_thread(
        process_query, request.query, [turn.model_dump() for turn in request.history],
    )
    logger.info("Запрос обработан за %.2f сек", time.monotonic() - started)
    if answer.startswith("ОШИБКА:"):
        raise HTTPException(502, answer)
    return {"answer": answer, "data": result}


@app.post("/api/reload")
async def reload_data():
    await asyncio.to_thread(winnum.clear_cache)
    return {"status": "ok", "source": "winnum", "message": "Кэш справочника сброшен. Данные запрашиваются по вопросу."}


install_chat_api(app, process_query)
install_bitrix_bot_api(app, BASE_DIR)
app.mount("/", StaticFiles(directory=str(BASE_DIR / "site"), html=True), name="static")
app = AccessLogMiddleware(app)


if __name__ == "__main__":
    uvicorn.run(app, host="localhost", port=8000)
