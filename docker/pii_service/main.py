import os
import logging
from contextlib import asynccontextmanager
from typing import Any, List, Optional

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool

from docker.pii_service.processing import AdmissionMiddleware, Processing

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s — %(message)s")
logger = logging.getLogger("pii-service")


# ── Схемы запросов и ответов ─────────────────────────────────────────────────

class AnalyzeRequest(BaseModel):
    text: str
    language: str = "en"
    score_threshold: Optional[float] = None
    entities: Optional[List[str]] = None
    # LiteLLM может слать дополнительные поля (ad_hoc_recognizers, correlation_id и др.)
    model_config = ConfigDict(extra="allow")


class EntityResult(BaseModel):
    entity_type: str
    start: int
    end: int
    score: float


class AnalyzerResultItem(BaseModel):
    entity_type: str
    start: int
    end: int
    score: float = 0.0


class OperatorResultItem(BaseModel):
    operator: str
    entity_type: str
    start: int
    end: int
    text: str  # плейсхолдер в анонимизированном тексте, напр. "<NAME>"


class AnonymizeRequest(BaseModel):
    text: str
    language: str = "en"
    # LiteLLM передаёт готовые результаты анализа чтобы не запускать детекцию повторно
    analyzer_results: Optional[List[AnalyzerResultItem]] = None
    anonymizers: Optional[Any] = None  # принимаем, не используем — всегда <ENTITY_TYPE>
    model_config = ConfigDict(extra="allow")


class AnonymizeResponse(BaseModel):
    text: str
    items: List[OperatorResultItem]  # нужны LiteLLM для логирования и deanonymization


# ── Инициализация детектора ──────────────────────────────────────────────────

_detector = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _detector
    app.state.processing = Processing()
    model_path = os.environ.get("PII_SPACY_MODEL_PATH", "alrosait/spacy_ru_core_news_lg_pii")
    logger.info(f"Загружаем HybridPIIDetector из {model_path} ...")
    from pii_detector import HybridPIIDetector
    _detector = HybridPIIDetector(spacy_model_path=model_path)
    logger.info("HybridPIIDetector готов ✓")
    yield
    logger.info("pii-service остановлен")


app = FastAPI(title="PII Service", version="2.0.0", lifespan=lifespan)
app.add_middleware(AdmissionMiddleware)


# ── Endpoints ────────────────────────────────────────────────────────────────

@app.get("/health")
def health():
    """Healthcheck для docker-compose depends_on.
    Возвращает 503 пока детектор не загружен.
    """
    if _detector is None:
        raise HTTPException(503, detail="Детектор инициализируется, подождите")
    return {"status": "ok", "detector_ready": True}


@app.post("/analyze", response_model=List[EntityResult])
async def analyze(req: AnalyzeRequest, request: Request):
    """Presidio-совместимый эндпоинт анализа.

    LiteLLM отправляет: {"text": "...", "language": "en", "entities": [...]}
    Возвращает список обнаруженных сущностей с позициями и score.
    """
    if _detector is None:
        raise HTTPException(503, detail="Детектор не готов")

    processing = request.app.state.processing
    async with processing.slot(request):
        results = await processing.analyze(request, _detector, req.text, req.language)

    # Фильтрация по конкретным типам если LiteLLM передал список
    if req.entities:
        results = [r for r in results if r.entity_type in req.entities]

    # Фильтрация по минимальному score если задан порог
    if req.score_threshold is not None:
        results = [r for r in results if r.score >= req.score_threshold]

    return [
        EntityResult(
            entity_type=r.entity_type,
            start=r.start,
            end=r.end,
            score=r.score,
        )
        for r in results
    ]


@app.post("/anonymize", response_model=AnonymizeResponse)
async def anonymize(req: AnonymizeRequest, request: Request):
    """Presidio-совместимый эндпоинт анонимизации.

    LiteLLM отправляет: {"text": "...", "analyzer_results": [...]}
    Возвращает {"text": "...", "items": [...]} где items описывают замены.

    Если analyzer_results переданы — используем их напрямую без повторного анализа.
    Если нет — запускаем полный пайплайн.
    """
    if _detector is None:
        raise HTTPException(503, detail="Детектор не готов")

    processing = request.app.state.processing
    results = req.analyzer_results
    if results == []:
        return AnonymizeResponse(text=req.text, items=[])
    async with processing.slot(request):
        if results is None:
            results = await processing.analyze(request, _detector, req.text, req.language)
            if not results:
                return AnonymizeResponse(text=req.text, items=[])
        return await run_in_threadpool(_apply_anonymization, req.text, results)


def _apply_anonymization(text, results):
    if isinstance(results[0], AnalyzerResultItem):
        # Реконструируем RecognizerResult из JSON чтобы не запускать анализ повторно
        from presidio_analyzer import RecognizerResult
        presidio_results = [
            RecognizerResult(
                entity_type=r.entity_type,
                start=r.start,
                end=r.end,
                score=r.score,
            )
            for r in results
        ]
    else:
        presidio_results = results

    engine_result = _detector._anonymizer.anonymize(
        text=text,
        analyzer_results=presidio_results,
    )

    items = [
        OperatorResultItem(
            operator=item.operator,
            entity_type=item.entity_type,
            start=item.start,
            end=item.end,
            text=item.text,
        )
        for item in (engine_result.items or [])
    ]

    return AnonymizeResponse(text=engine_result.text or '', items=items)
