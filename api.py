from fastapi import FastAPI, Depends, HTTPException, UploadFile, File, Query, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, FileResponse, StreamingResponse
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from typing import List, Optional, Dict
from pydantic import BaseModel
from datetime import datetime
import json
import openpyxl
from io import BytesIO
import tempfile
import os
import uuid
import logging

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('api.log'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

from database import get_db, Article, ProcessedFile, MatchedArticle, ProductMapping, ConfirmedMapping, init_db
from file_processor import FileProcessor
from config import Config
from difflib import SequenceMatcher
import httpx

app = FastAPI(title="Article Matcher API", version="1.0.0")

# CORS настройки
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # В продакшене указать конкретные домены
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

file_processor = FileProcessor()

# Pydantic модели
class ArticleCreate(BaseModel):
    article_number: str
    name: str
    description: Optional[str] = None
    price: Optional[float] = None
    category: Optional[str] = None

class ArticleResponse(BaseModel):
    id: int
    article_number: str
    name: str
    description: Optional[str]
    price: Optional[float]
    category: Optional[str]
    created_at: datetime
    
    class Config:
        from_attributes = True

class MatchedArticleResponse(BaseModel):
    id: int
    article_id: int
    article_number: str
    article_name: str
    found_text: str
    confidence: float
    created_at: datetime
    
    class Config:
        from_attributes = True

class ProcessedFileResponse(BaseModel):
    id: int
    user_id: int
    file_name: str
    file_type: str
    status: str
    matched_articles: List[MatchedArticleResponse]
    created_at: datetime
    
    class Config:
        from_attributes = True

# API Endpoints

@app.on_event("startup")
async def startup_event():
    """Инициализация при запуске"""
    await init_db()

@app.get("/")
async def root():
    """Корневой endpoint"""
    return {"message": "Article Matcher API", "version": "1.0.0"}

@app.get("/api/articles", response_model=List[ArticleResponse])
async def get_articles(
    skip: int = 0,
    limit: int = 100,
    search: Optional[str] = None,
    db: AsyncSession = Depends(get_db)
):
    """Получение списка артикулов"""
    query = select(Article)
    
    if search:
        query = query.where(
            Article.article_number.contains(search) |
            Article.name.contains(search)
        )
    
    query = query.offset(skip).limit(limit)
    result = await db.execute(query)
    articles = result.scalars().all()
    return articles

@app.post("/api/articles", response_model=ArticleResponse)
async def create_article(
    article: ArticleCreate,
    db: AsyncSession = Depends(get_db)
):
    """Создание нового артикула"""
    # Проверка на дубликат
    existing = await db.execute(
        select(Article).where(Article.article_number == article.article_number)
    )
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Артикул уже существует")
    
    db_article = Article(**article.dict())
    db.add(db_article)
    await db.commit()
    await db.refresh(db_article)
    return db_article

@app.get("/api/articles/{article_id}", response_model=ArticleResponse)
async def get_article(article_id: int, db: AsyncSession = Depends(get_db)):
    """Получение артикула по ID"""
    result = await db.execute(select(Article).where(Article.id == article_id))
    article = result.scalar_one_or_none()
    if not article:
        raise HTTPException(status_code=404, detail="Артикул не найден")
    return article

@app.delete("/api/articles/{article_id}")
async def delete_article(article_id: int, db: AsyncSession = Depends(get_db)):
    """Удаление артикула"""
    result = await db.execute(select(Article).where(Article.id == article_id))
    article = result.scalar_one_or_none()
    if not article:
        raise HTTPException(status_code=404, detail="Артикул не найден")
    
    await db.delete(article)
    await db.commit()
    return {"message": "Артикул удален"}

@app.post("/api/files/upload")
async def upload_file(
    file: UploadFile = File(...),
    user_id: int = Query(...),
    db: AsyncSession = Depends(get_db)
):
    """Загрузка и обработка файла"""
    try:
        # Проверка типа файла
        if file.content_type not in Config.SUPPORTED_IMAGE_TYPES + Config.SUPPORTED_DOCUMENT_TYPES:
            raise HTTPException(
                status_code=400,
                detail=f"Неподдерживаемый тип файла: {file.content_type}"
            )
        
        # Чтение файла
        file_bytes = await file.read()
        
        # Проверка размера файла
        if len(file_bytes) > Config.MAX_FILE_SIZE:
            max_size_mb = Config.MAX_FILE_SIZE / (1024 * 1024)
            file_size_mb = len(file_bytes) / (1024 * 1024)
            raise HTTPException(
                status_code=400, 
                detail=f"Файл слишком большой. Размер файла: {file_size_mb:.2f} МБ. Максимальный размер: {max_size_mb} МБ"
            )
        
        # Сохранение файла
        file_path = await file_processor.save_file(file_bytes, file.filename)
        
        # Создание записи в БД
        processed_file = ProcessedFile(
            user_id=user_id,
            file_name=file.filename,
            file_type=file.content_type,
            file_path=file_path,
            status="processing"
        )
        db.add(processed_file)
        await db.commit()
        await db.refresh(processed_file)
        
        # Извлечение текста
        extracted_text = await file_processor.process_file(file_path, file.content_type)
        
        # Получение артикулов из базы
        result = await db.execute(select(Article))
        articles = result.scalars().all()
        article_numbers = [article.article_number for article in articles]
        
        # Поиск совпадений
        matches = file_processor.extract_article_numbers(extracted_text, article_numbers)
        
        # Обновление записи
        processed_file.extracted_text = extracted_text[:10000]
        processed_file.matched_articles = json.dumps(matches, ensure_ascii=False)
        processed_file.status = "completed"
        
        # Сохранение деталей совпадений
        for match in matches:
            article_result = await db.execute(
                select(Article).where(Article.article_number == match["article"])
            )
            article = article_result.scalar_one_or_none()
            
            if article:
                matched_article = MatchedArticle(
                    processed_file_id=processed_file.id,
                    article_id=article.id,
                    found_text=match["found_text"],
                    confidence=match["confidence"]
                )
                db.add(matched_article)
        
        await db.commit()
        await db.refresh(processed_file)
        
        return {
            "id": processed_file.id,
            "status": "completed",
            "matches_count": len(matches),
            "matches": matches[:20]  # Первые 20 совпадений
        }
        
    except Exception as e:
        # Обновляем статус на ошибку
        if 'processed_file' in locals():
            processed_file.status = "error"
            await db.commit()
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/files", response_model=List[ProcessedFileResponse])
async def get_files(
    user_id: Optional[int] = None,
    skip: int = 0,
    limit: int = 50,
    db: AsyncSession = Depends(get_db)
):
    """Получение списка обработанных файлов"""
    query = select(ProcessedFile)
    
    if user_id:
        query = query.where(ProcessedFile.user_id == user_id)
    
    query = query.order_by(ProcessedFile.created_at.desc()).offset(skip).limit(limit)
    result = await db.execute(query)
    files = result.scalars().all()
    
    # Загружаем совпадения для каждого файла
    response = []
    for file in files:
        matches_result = await db.execute(
            select(MatchedArticle, Article)
            .join(Article, MatchedArticle.article_id == Article.id)
            .where(MatchedArticle.processed_file_id == file.id)
        )
        matches = matches_result.all()
        
        matched_articles = []
        for matched, article in matches:
            matched_articles.append(MatchedArticleResponse(
                id=matched.id,
                article_id=article.id,
                article_number=article.article_number,
                article_name=article.name,
                found_text=matched.found_text,
                confidence=matched.confidence,
                created_at=matched.created_at
            ))
        
        response.append(ProcessedFileResponse(
            id=file.id,
            user_id=file.user_id,
            file_name=file.file_name,
            file_type=file.file_type,
            status=file.status,
            matched_articles=matched_articles,
            created_at=file.created_at
        ))
    
    return response

@app.get("/api/files/{file_id}", response_model=ProcessedFileResponse)
async def get_file(file_id: int, db: AsyncSession = Depends(get_db)):
    """Получение деталей обработанного файла"""
    result = await db.execute(select(ProcessedFile).where(ProcessedFile.id == file_id))
    file = result.scalar_one_or_none()
    
    if not file:
        raise HTTPException(status_code=404, detail="Файл не найден")
    
    # Загружаем совпадения
    matches_result = await db.execute(
        select(MatchedArticle, Article)
        .join(Article, MatchedArticle.article_id == Article.id)
        .where(MatchedArticle.processed_file_id == file_id)
    )
    matches = matches_result.all()
    
    matched_articles = []
    for matched, article in matches:
        matched_articles.append(MatchedArticleResponse(
            id=matched.id,
            article_id=article.id,
            article_number=article.article_number,
            article_name=article.name,
            found_text=matched.found_text,
            confidence=matched.confidence,
            created_at=matched.created_at
        ))
    
    return ProcessedFileResponse(
        id=file.id,
        user_id=file.user_id,
        file_name=file.file_name,
        file_type=file.file_type,
        status=file.status,
        matched_articles=matched_articles,
        created_at=file.created_at
    )

@app.get("/api/stats")
async def get_stats(db: AsyncSession = Depends(get_db)):
    """Получение статистики"""
    articles_count = await db.scalar(select(func.count(Article.id)))
    files_count = await db.scalar(select(func.count(ProcessedFile.id)))
    matches_count = await db.scalar(select(func.count(MatchedArticle.id)))
    
    return {
        "articles_count": articles_count,
        "files_count": files_count,
        "matches_count": matches_count
    }

# ========== API для работы с таблицей сопоставления ==========

class ProductMappingCreate(BaseModel):
    # Старые поля (для совместимости)
    code_1c: Optional[str] = None
    bortlanger: Optional[str] = None
    epiroc: Optional[str] = None
    almazgeobur: Optional[str] = None
    competitors: Optional[dict] = None
    
    # Новые базовые поля
    article_bl: Optional[str] = None  # артикул bl
    article_agb: Optional[str] = None  # артикул агб
    variant_1: Optional[str] = None  # вариант подбора 1
    variant_2: Optional[str] = None  # вариант подбора 2
    variant_3: Optional[str] = None  # вариант подбора 3
    variant_4: Optional[str] = None  # вариант подбора 4
    variant_5: Optional[str] = None  # вариант подбора 5
    variant_6: Optional[str] = None  # вариант подбора 6
    variant_7: Optional[str] = None  # вариант подбора 7
    variant_8: Optional[str] = None  # вариант подбора 8
    unit: Optional[str] = None  # ед.изм.
    code: Optional[str] = None  # код
    nomenclature_agb: Optional[str] = None  # номенклатура агб
    packaging: Optional[str] = None  # фасовка для химии, кг.

class ProductMappingResponse(BaseModel):
    id: int
    # Старые поля (для совместимости)
    code_1c: Optional[str]
    bortlanger: Optional[str]
    epiroc: Optional[str]
    almazgeobur: Optional[str]
    competitors: Optional[dict]
    
    # Новые базовые поля
    article_bl: Optional[str]
    article_agb: Optional[str]
    variant_1: Optional[str]
    variant_2: Optional[str]
    variant_3: Optional[str]
    variant_4: Optional[str]
    variant_5: Optional[str]
    variant_6: Optional[str]
    variant_7: Optional[str]
    variant_8: Optional[str]
    unit: Optional[str]
    code: Optional[str]
    nomenclature_agb: Optional[str]
    packaging: Optional[str]
    
    created_at: datetime
    updated_at: datetime
    
    class Config:
        from_attributes = True

class ProductMappingSearchResponse(BaseModel):
    mapping: ProductMappingResponse
    match_score: float
    matched_fields: List[str]

async def ai_analyze_excel_structure(file_path: str) -> Optional[Dict]:
    """Использует AI для анализа структуры Excel файла и определения столбцов"""
    if not Config.POLZA_API_KEY:
        return None
    
    try:
        workbook = openpyxl.load_workbook(file_path, data_only=True)
        if not workbook.sheetnames:
            return None
        
        # Берем первый лист
        sheet = workbook[workbook.sheetnames[0]]
        
        # Собираем первые 10 строк для анализа
        sample_data = []
        for row_idx, row in enumerate(sheet.iter_rows(max_row=10, values_only=True), start=1):
            row_data = [str(cell) if cell is not None else '' for cell in row]
            sample_data.append({
                'row': row_idx,
                'values': row_data[:20]  # Первые 20 столбцов
            })
        
        # Формируем промпт для AI
        prompt = f"""Ты помощник для анализа структуры Excel таблицы.

Данные из файла (первые 10 строк):
{json.dumps(sample_data, ensure_ascii=False, indent=2)}

Задача: определи структуру таблицы и найди столбец, который содержит:
1. Артикулы или номера товаров (приоритет)
2. Если артикула нет - номенклатуру/название товара

ВАЖНО: 
- Столбцы нумеруются с 1 (первый столбец = 1)
- Если в первой строке есть заголовки - используй их для определения
- Верни номер столбца (начиная с 1), который содержит артикул/номер или номенклатуру

Ответь ТОЛЬКО в формате JSON:
{{
    "article_column": <номер столбца с артикулом/номером или null>,
    "nomenclature_column": <номер столбца с номенклатурой/названием или null>,
    "header_row": <номер строки с заголовками (обычно 1) или null>,
    "reasoning": "<краткое объяснение>"
}}"""

        # Вызываем Polza.ai API через HTTP
        ai_response = None
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.post(
                    f"{Config.POLZA_BASE_URL}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {Config.POLZA_API_KEY}",
                        "Content-Type": "application/json"
                    },
                    json={
                        "model": Config.POLZA_MODEL,
                        "messages": [
                            {"role": "system", "content": "Ты помощник для анализа структуры таблиц. Отвечай только в формате JSON."},
                            {"role": "user", "content": prompt}
                        ],
                        "temperature": 0.2,
                        "max_tokens": 300
                    }
                )
                response.raise_for_status()
                result = response.json()
                ai_response = result["choices"][0]["message"]["content"].strip()
        except Exception as e:
            logger.warning(f"Ошибка AI-анализа структуры (HTTP): {e}")
            return None
        
        # Парсим ответ AI
        if not ai_response:
            return None
        try:
            if ai_response.startswith("```"):
                ai_response = ai_response.split("```")[1]
                if ai_response.startswith("json"):
                    ai_response = ai_response[4:]
            ai_response = ai_response.strip()
            
            ai_result = json.loads(ai_response)
            return ai_result
        except json.JSONDecodeError:
            return None
    except Exception as e:
        logger.warning(f"Ошибка AI-анализа структуры: {e}")
        return None

async def ai_interpret_text(recognized_text: str, available_mappings: List[ProductMapping], db: AsyncSession) -> Optional[Dict]:
    """Использует AI для интерпретации распознанного текста и поиска в БД с дообучением на подтвержденных примерах"""
    if not Config.POLZA_API_KEY:
        return None  # Если нет API ключа, возвращаем None
    
    try:
        # Проверяем точное совпадение с подтвержденными сопоставлениями (быстрая проверка)
        confirmed_result = await db.execute(
            select(ConfirmedMapping).where(
                ConfirmedMapping.recognized_text.ilike(f"%{recognized_text}%")
            ).order_by(ConfirmedMapping.user_confirmed.desc(), ConfirmedMapping.updated_at.desc()).limit(1)
        )
        confirmed = confirmed_result.scalar_one_or_none()
        if confirmed:
            # Находим mapping по ID
            mapping_result = await db.execute(
                select(ProductMapping).where(ProductMapping.id == confirmed.mapping_id)
            )
            mapping = mapping_result.scalar_one_or_none()
            if mapping:
                # Если есть точное совпадение, возвращаем сразу
                if recognized_text.strip().lower() == confirmed.recognized_text.strip().lower():
                    return {
                        'mapping_id': mapping.id,
                        'match_score': 100.0,  # Подтвержденные сопоставления имеют 100%
                        'is_confirmed': True,
                        'mapping': mapping
                    }
        
        # Получаем примеры подтвержденных сопоставлений для дообучения (few-shot learning)
        confirmed_examples_result = await db.execute(
            select(ConfirmedMapping, ProductMapping)
            .join(ProductMapping, ConfirmedMapping.mapping_id == ProductMapping.id)
            .order_by(ConfirmedMapping.user_confirmed.desc(), ConfirmedMapping.updated_at.desc())
            .limit(5)  # Берем 5 последних подтвержденных примеров
        )
        confirmed_examples = confirmed_examples_result.all()
        
        # Подготавливаем примеры для промпта
        learning_examples = []
        for confirmed_mapping, product_mapping in confirmed_examples:
            learning_examples.append({
                'запрос': confirmed_mapping.recognized_text,
                'результат': {
                    'id': product_mapping.id,
                    'артикул_АГБ': product_mapping.article_agb or '',
                    'номенклатура_АГБ': product_mapping.nomenclature_agb or '',
                    'артикул_BL': product_mapping.article_bl or '',
                    'код': product_mapping.code or '',
                }
            })
        
        # Подготавливаем данные базы для поиска (увеличиваем до 50 записей для лучшего поиска)
        # Приоритет записям с артикулом АГБ
        mappings_with_agb = [m for m in available_mappings if m.article_agb][:50]
        if not mappings_with_agb:
            mappings_with_agb = available_mappings[:50]
        
        sample_data = []
        for m in mappings_with_agb:
            competitors = m.competitors
            try:
                if isinstance(competitors, dict):
                    competitors = list(competitors.values())
                elif isinstance(competitors, str):
                    competitors = [competitors]
                elif not isinstance(competitors, list):
                    competitors = []
            except Exception:
                competitors = []

            sample_data.append({
                'id': m.id,
                'артикул_АГБ': m.article_agb or '',
                'артикул_BL': m.article_bl or '',
                'номенклатура_АГБ': m.nomenclature_agb or '',
                'код': m.code or '',
                'вариант_1': m.variant_1 or '',
                'вариант_2': m.variant_2 or '',
                'вариант_3': m.variant_3 or '',
                'конкуренты': competitors[:3],
            })
        
        # Формируем промпт для AI с новым форматом
        examples_text = ""
        if learning_examples:
            examples_text = f"\n\nПримеры правильных сопоставлений (используй их как образец):\n{json.dumps(learning_examples, ensure_ascii=False, indent=2)}"
        
        prompt = f"""Мне пришел запрос на: "{recognized_text}"

Подбери из нашей базы данных максимально подходящий вариант. База данных содержит {len(available_mappings)} записей.

Доступные варианты в базе данных:
{json.dumps(sample_data, ensure_ascii=False, indent=2)}{examples_text}

Задача: найди ОДИН наиболее подходящий вариант из базы данных для запроса "{recognized_text}".
Учитывай возможные опечатки, сокращения, вариации написания и синонимы.
Ищи совпадения по артикулам, кодам, номенклатуре и вариантам подбора.

ВАЖНО: 
- Верни ТОЛЬКО ОДИН результат (самый подходящий)
- Если уверенность менее 50%, верни mapping_id: null
- Используй примеры правильных сопоставлений выше как образец для понимания логики

Ответь ТОЛЬКО в формате JSON:
{{
    "mapping_id": <id записи из базы или null>,
    "confidence": <0-100, процент уверенности>,
    "reasoning": "<краткое объяснение почему выбран именно этот вариант>"
}}"""

        # Вызываем Polza.ai API через HTTP
        ai_response = None
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.post(
                    f"{Config.POLZA_BASE_URL}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {Config.POLZA_API_KEY}",
                        "Content-Type": "application/json"
                    },
                    json={
                        "model": Config.POLZA_MODEL,
                        "messages": [
                            {"role": "system", "content": "Ты помощник для поиска соответствий в базе данных товаров. Твоя задача - подобрать ОДИН максимально подходящий вариант из базы данных для каждого запроса. Отвечай только в формате JSON."},
                            {"role": "user", "content": prompt}
                        ],
                        "temperature": 0.2,
                        "max_tokens": 300
                    }
                )
                response.raise_for_status()
                result = response.json()
                ai_response = result["choices"][0]["message"]["content"].strip()
        except Exception as e:
            logger.warning(f"Ошибка AI-поиска (HTTP): {e}")
            return None
        
        # Парсим ответ AI
        if not ai_response:
            return None
        try:
            # Убираем markdown код блоки если есть
            if ai_response.startswith("```"):
                ai_response = ai_response.split("```")[1]
                if ai_response.startswith("json"):
                    ai_response = ai_response[4:]
            ai_response = ai_response.strip()
            
            ai_result = json.loads(ai_response)
            
            allowed_ids = {m.id for m in available_mappings}
            if ai_result.get('mapping_id') and ai_result.get('confidence', 0) >= 50:
                if ai_result['mapping_id'] not in allowed_ids:
                    logger.warning("AI вернул mapping_id вне базы данных, игнорирую результат")
                    return None
                # Находим mapping по ID
                mapping_result = await db.execute(
                    select(ProductMapping).where(ProductMapping.id == ai_result['mapping_id'])
                )
                mapping = mapping_result.scalar_one_or_none()
                if mapping:
                    return {
                        'mapping_id': mapping.id,
                        'match_score': float(ai_result.get('confidence', 0)),
                        'is_ai_match': True,
                        'reasoning': ai_result.get('reasoning', ''),
                        'mapping': mapping
                    }
        except json.JSONDecodeError as e:
            logger.warning(f"Ошибка парсинга ответа AI: {e}, ответ: {ai_response}")
            pass  # Если не удалось распарсить, возвращаем None
        
        return None
    except Exception as e:
        logger.error(f"Ошибка AI-поиска: {e}")
        import traceback
        logger.error(traceback.format_exc())
        return None  # В случае ошибки возвращаем None, будет использован обычный поиск

def is_text_query(query: str) -> bool:
    """Определяет, является ли запрос текстом (наименованием) или кодом/номером"""
    if not query or len(query.strip()) < 2:
        return False
    
    query = query.strip()
    
    # Если запрос содержит пробелы - это текст
    if ' ' in query:
        return True
    
    # Если запрос длиннее 15 символов - скорее всего текст
    if len(query) > 15:
        return True
    
    # Если запрос содержит только цифры и короткий - это код
    if query.isdigit() and len(query) <= 15:
        return False
    
    # Если запрос содержит буквы и цифры без пробелов и короткий - это код
    if len(query) <= 15 and not ' ' in query:
        # Проверяем, есть ли хотя бы одна буква
        has_letters = any(c.isalpha() for c in query)
        if has_letters and len(query) <= 15:
            # Если короткий и содержит буквы - может быть кодом типа "ABC123"
            return False
    
    # Если запрос содержит кириллицу - это текст
    if any('\u0400' <= c <= '\u04FF' for c in query):
        return True
    
    # По умолчанию считаем кодом, если короткий
    return len(query) > 15

def calculate_similarity(text1: str, text2: str) -> float:
    """Вычисляет процент совпадения между двумя строками на основе совпадения слов"""
    if not text1 or not text2:
        return 0.0
    
    # Нормализуем тексты: приводим к нижнему регистру и разбиваем на слова
    import re
    words1 = set(re.findall(r'\w+', text1.lower()))
    words2 = set(re.findall(r'\w+', text2.lower()))
    
    if not words1 or not words2:
        return 0.0
    
    # Находим точные совпадения слов
    exact_matches = words1.intersection(words2)
    
    # Если есть точные совпадения, считаем процент на их основе
    if exact_matches:
        # Процент = (количество совпавших слов / количество слов в запросе) * 100
        # Но также учитываем, сколько слов из текста совпало
        match_ratio = len(exact_matches) / len(words1)
        # Дополнительный бонус, если все слова запроса найдены
        if len(exact_matches) == len(words1):
            match_ratio = 1.0
        return match_ratio * 100
    
    # Если нет точных совпадений, используем частичное совпадение
    # Проверяем, содержит ли текст2 слова из text1 (частичное совпадение)
    partial_score = 0.0
    for word1 in words1:
        for word2 in words2:
            if word1 in word2 or word2 in word1:
                partial_score += 0.5  # Частичное совпадение дает 50% от полного
                break
    
    if partial_score > 0:
        return (partial_score / len(words1)) * 100
    
    # Если нет даже частичных совпадений, используем SequenceMatcher как fallback
    return SequenceMatcher(None, text1.lower(), text2.lower()).ratio() * 100

def normalize_field(value: Optional[str]) -> Optional[str]:
    """Нормализует поле: пустые значения и "-" становятся None"""
    if not value or value.strip() == '' or value.strip() == '-':
        return None
    return value.strip()

def parse_query(query: str) -> dict:
    """
    Парсит запрос и извлекает артикул и наименование.
    Возвращает словарь с ключами: article, nomenclature, full_query
    
    Примеры:
    - "Переходник релитовый 3545407" -> article="3545407", nomenclature="Переходник релитовый"
    - "3545407 Переходник релитовый" -> article="3545407", nomenclature="Переходник релитовый"
    - "EZ-MUD DP PHPA полиакриламид флотек" -> article=None, nomenclature="EZ-MUD DP PHPA полиакриламид флотек"
    """
    if not query or not query.strip():
        return {'article': None, 'nomenclature': None, 'full_query': query}
    
    query = query.strip()
    import re
    
    # Паттерн для артикула: последовательность цифр, букв, дефисов, слэшей
    # Артикул обычно содержит цифры и может быть в начале, середине или конце
    # Ищем паттерны типа: 3545407, 42913, 3055147-1, 3540156 и т.д.
    
    # Сначала ищем чисто цифровые артикулы (наиболее вероятные)
    numeric_pattern = r'\b(\d{4,20})\b'  # От 4 до 20 цифр
    numeric_matches = re.findall(numeric_pattern, query)
    
    # Затем ищем артикулы с буквами и дефисами (например, 3055147-1)
    alphanumeric_pattern = r'\b([A-Za-z0-9\-/]{3,20})\b'
    alphanumeric_matches = re.findall(alphanumeric_pattern, query)
    
    # Объединяем и фильтруем результаты
    potential_articles = []
    
    # Добавляем числовые артикулы (приоритет)
    for match in numeric_matches:
        if len(match) >= 4 and len(match) <= 20:
            potential_articles.append(match)
    
    # Добавляем буквенно-цифровые артикулы (если содержат цифры)
    for match in alphanumeric_matches:
        if any(c.isdigit() for c in match) and len(match) >= 3 and len(match) <= 20:
            # Исключаем слишком "словные" паттерны (больше букв, чем цифр)
            digit_count = sum(1 for c in match if c.isdigit())
            if digit_count >= 2 or (digit_count >= 1 and len(match) <= 10):
                if match not in potential_articles:
                    potential_articles.append(match)
    
    # Выбираем наиболее вероятный артикул (самый длинный числовой или первый найденный)
    found_article = None
    if potential_articles:
        # Приоритет: сначала чисто числовые, затем буквенно-цифровые
        numeric_articles = [a for a in potential_articles if a.isdigit()]
        if numeric_articles:
            # Берем самый длинный числовой артикул
            found_article = max(numeric_articles, key=len)
        else:
            # Берем первый буквенно-цифровой
            found_article = potential_articles[0]
    
    # Если нашли артикул, извлекаем наименование (остальная часть запроса)
    if found_article:
        # Удаляем артикул из запроса (с учетом границ слов)
        # Используем регулярное выражение для точного удаления
        pattern = r'\b' + re.escape(found_article) + r'\b'
        nomenclature = re.sub(pattern, '', query).strip()
        # Убираем лишние пробелы
        nomenclature = ' '.join(nomenclature.split())
        if not nomenclature or len(nomenclature) < 2:
            nomenclature = None
    else:
        nomenclature = query
        if not nomenclature or len(nomenclature) < 2:
            nomenclature = None
    
    return {
        'article': found_article,
        'nomenclature': nomenclature,
        'full_query': query
    }

def find_mapping_by_priority(query_article: str, query_nomenclature: Optional[str], all_mappings: List[ProductMapping]) -> Optional[ProductMapping]:
    """
    Находит сопоставление по приоритету (как в чате DeepSeek):
    1. Сначала проверяет варианты подбора (variant_1 - variant_8) - ПРИОРИТЕТ!
    2. Затем артикул BL (article_bl)
    3. Затем артикул нашей фирмы (article_agb)
    4. Если есть наименование - уточняет по нему, но артикул имеет приоритет
    
    Важно: согласно примеру из чата, если артикул найден в вариантах подбора,
    это правильный результат, даже если наименование не совпадает точно.
    """
    if not query_article or not all_mappings:
        return None
    
    try:
        # Нормализуем артикул для поиска (убираем пробелы, приводим к строке)
        query_article = str(query_article).strip()
        if not query_article:
            return None
    except Exception as e:
        logger.warning(f"Ошибка при нормализации артикула: {e}")
        return None
    
    # Приоритет 1: Ищем в вариантах подбора (variant_1 - variant_8) - ВАЖНО: это приоритет!
    # Сначала ищем точные совпадения
    exact_variant_matches = []
    partial_variant_matches = []
    
    try:
        for mapping in all_mappings:
            if not mapping:
                continue
            try:
                variants = [
                    mapping.variant_1, mapping.variant_2, mapping.variant_3, mapping.variant_4,
                    mapping.variant_5, mapping.variant_6, mapping.variant_7, mapping.variant_8
                ]
                
                for variant in variants:
                    if variant:
                        try:
                            variant_str = str(variant).strip()
                            # Убираем слова "старый" и подобные из варианта для сравнения
                            variant_clean = variant_str.replace(' старый', '').replace('старый', '').strip()
                            
                            # Точное совпадение (наибольший приоритет)
                            if variant_clean == query_article:
                                exact_variant_matches.append(mapping)
                                break
                            # Частичное совпадение (артикул содержится в варианте или наоборот)
                            elif query_article in variant_clean or variant_clean in query_article:
                                if mapping not in partial_variant_matches:
                                    partial_variant_matches.append(mapping)
                        except Exception as e:
                            # Пропускаем ошибки при обработке варианта
                            continue
            except Exception as e:
                # Пропускаем ошибки при обработке mapping
                continue
    except Exception as e:
        logger.warning(f"Ошибка при поиске в вариантах подбора: {e}")
    
    # Если есть точные совпадения в вариантах подбора - возвращаем первое
    if exact_variant_matches:
        # Если есть наименование, пытаемся выбрать лучшее совпадение
        if query_nomenclature:
            best_match = None
            best_score = 0
            for mapping in exact_variant_matches:
                if mapping.nomenclature_agb:
                    score = calculate_similarity(query_nomenclature, mapping.nomenclature_agb)
                    if score > best_score:
                        best_score = score
                        best_match = mapping
            if best_match:
                return best_match
        return exact_variant_matches[0]
    
    # Если есть частичные совпадения в вариантах подбора - возвращаем первое
    if partial_variant_matches:
        if query_nomenclature:
            best_match = None
            best_score = 0
            for mapping in partial_variant_matches:
                if mapping.nomenclature_agb:
                    score = calculate_similarity(query_nomenclature, mapping.nomenclature_agb)
                    if score > best_score:
                        best_score = score
                        best_match = mapping
            if best_match:
                return best_match
        return partial_variant_matches[0]
    
    # Приоритет 2: Ищем в артикуле BL
    try:
        for mapping in all_mappings:
            if not mapping:
                continue
            try:
                if mapping.article_bl:
                    article_bl_str = str(mapping.article_bl).strip()
                    if article_bl_str == query_article:
                        # Точное совпадение - возвращаем сразу
                        return mapping
                    elif query_article in article_bl_str or article_bl_str in query_article:
                        # Частичное совпадение - сохраняем для проверки наименования
                        if query_nomenclature:
                            try:
                                if mapping.nomenclature_agb and calculate_similarity(query_nomenclature, str(mapping.nomenclature_agb)) > 30:
                                    return mapping
                            except:
                                pass
                        else:
                            return mapping
            except Exception as e:
                continue
    except Exception as e:
        logger.warning(f"Ошибка при поиске в артикуле BL: {e}")
    
    # Приоритет 3: Ищем в артикуле нашей фирмы
    try:
        for mapping in all_mappings:
            if not mapping:
                continue
            try:
                if mapping.article_agb:
                    article_agb_str = str(mapping.article_agb).strip()
                    if article_agb_str == query_article:
                        return mapping
                    elif query_article in article_agb_str or article_agb_str in query_article:
                        if query_nomenclature:
                            try:
                                if mapping.nomenclature_agb and calculate_similarity(query_nomenclature, str(mapping.nomenclature_agb)) > 30:
                                    return mapping
                            except:
                                pass
                        else:
                            return mapping
            except Exception as e:
                continue
    except Exception as e:
        logger.warning(f"Ошибка при поиске в артикуле АГБ: {e}")
    
    return None

def find_mapping_by_nomenclature(query_nomenclature: str, all_mappings: List[ProductMapping]) -> Optional[tuple]:
    """
    Находит сопоставление только по наименованию.
    Возвращает кортеж (mapping, score) с наилучшим совпадением.
    """
    if not query_nomenclature or not query_nomenclature.strip():
        return None
    
    query_nomenclature = query_nomenclature.strip()
    best_match = None
    best_score = 0.0
    
    for mapping in all_mappings:
        if mapping and mapping.nomenclature_agb:
            try:
                score = calculate_similarity(query_nomenclature, str(mapping.nomenclature_agb))
                if score > best_score:
                    best_score = score
                    best_match = mapping
            except Exception as e:
                # Пропускаем ошибки при сравнении
                logger.warning(f"Ошибка при сравнении наименований: {e}")
                continue
    
    if best_match and best_score >= 50:  # Минимальный порог совпадения
        return (best_match, best_score)
    
    return None

@app.post("/api/mappings", response_model=ProductMappingResponse)
async def create_mapping(mapping: ProductMappingCreate, db: AsyncSession = Depends(get_db)):
    """Создание новой строки в таблице сопоставления"""
    db_mapping = ProductMapping(
        # Старые поля
        code_1c=normalize_field(mapping.code_1c),
        bortlanger=normalize_field(mapping.bortlanger),
        epiroc=normalize_field(mapping.epiroc),
        almazgeobur=normalize_field(mapping.almazgeobur),
        competitors=mapping.competitors or {},
        # Новые базовые поля
        article_bl=normalize_field(mapping.article_bl),
        article_agb=normalize_field(mapping.article_agb),
        variant_1=normalize_field(mapping.variant_1),
        variant_2=normalize_field(mapping.variant_2),
        variant_3=normalize_field(mapping.variant_3),
        variant_4=normalize_field(mapping.variant_4),
        variant_5=normalize_field(mapping.variant_5),
        variant_6=normalize_field(mapping.variant_6),
        variant_7=normalize_field(mapping.variant_7),
        variant_8=normalize_field(mapping.variant_8),
        unit=normalize_field(mapping.unit),
        code=normalize_field(mapping.code),
        nomenclature_agb=normalize_field(mapping.nomenclature_agb),
        packaging=normalize_field(mapping.packaging)
    )
    db.add(db_mapping)
    await db.commit()
    await db.refresh(db_mapping)
    return db_mapping

@app.get("/api/mappings")
async def get_mappings(
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db)
):
    """Получение всех строк таблицы с пагинацией"""
    try:
        # Получаем общее количество записей
        count_result = await db.execute(select(func.count(ProductMapping.id)))
        total = count_result.scalar() or 0
        
        # Получаем данные с пагинацией
        result = await db.execute(
            select(ProductMapping)
            .order_by(ProductMapping.id)
            .offset(skip)
            .limit(limit)
        )
        mappings = result.scalars().all()
        
        return {
            "items": [ProductMappingResponse.model_validate(m) for m in mappings],
            "total": total,
            "skip": skip,
            "limit": limit
        }
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Ошибка при загрузке таблицы: {str(e)}")

@app.get("/api/mappings/search-simple")
async def search_mappings_simple(
    query: str = Query(..., description="Поисковый запрос (артикул, наименование или оба)"),
    db: AsyncSession = Depends(get_db)
):
    """
    Поиск сопоставления в формате из чата DeepSeek.
    Возвращает строку в формате: Артикул запроса; Наименование в запросе; Наименование ответа; Артикул нашей фирмы; Артикул BL
    
    Алгоритм поиска:
    1. Если есть артикул - искать в вариантах подбора (variant_1-8), затем в артикуле BL, затем в артикуле АГБ
    2. Если есть только наименование - искать по тексту в столбце Наименование
    3. Если есть и то, и другое - сначала по артикулу, затем уточнять по наименованию
    """
    try:
        if not query or not query.strip():
            return {"result": "; ; ; ;", "found": False}
        
        query = query.strip()
        
        # Получаем все сопоставления
        result = await db.execute(select(ProductMapping))
        all_mappings = result.scalars().all()
        
        # Парсим запрос
        parsed = parse_query(query)
        query_article = parsed['article']
        query_nomenclature = parsed['nomenclature']
        
        found_mapping = None
        
        # Если есть артикул - ищем по приоритету
        if query_article:
            found_mapping = find_mapping_by_priority(query_article, query_nomenclature, all_mappings)
        
        # Если не нашли по артикулу и есть наименование - ищем по наименованию
        if not found_mapping and query_nomenclature:
            nom_result = find_mapping_by_nomenclature(query_nomenclature, all_mappings)
            if nom_result:
                found_mapping, _ = nom_result
        
        # Если ничего не найдено
        if not found_mapping:
            article_str = query_article or ""
            nomenclature_str = query_nomenclature or query
            return {
                "result": f"{article_str}; {nomenclature_str}; ; ;",
                "found": False,
                "format": "Артикул запроса; Наименование в запросе; Наименование ответа; Артикул нашей фирмы; Артикул BL"
            }
        
        # Формируем ответ в нужном формате
        article_str = query_article or ""
        nomenclature_str = query_nomenclature or query
        answer_nomenclature = found_mapping.nomenclature_agb or ""
        answer_article_agb = found_mapping.article_agb or ""
        answer_article_bl = found_mapping.article_bl or ""
        
        result_string = f"{article_str}; {nomenclature_str}; {answer_nomenclature}; {answer_article_agb}; {answer_article_bl}"
        
        return {
            "result": result_string,
            "found": True,
            "format": "Артикул запроса; Наименование в запросе; Наименование ответа; Артикул нашей фирмы; Артикул BL",
            "mapping_id": found_mapping.id
        }
        
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Ошибка при поиске: {str(e)}")

@app.get("/api/mappings/search", response_model=List[ProductMappingSearchResponse])
async def search_mappings(
    query: str = Query(..., description="Поисковый запрос"),
    min_score: float = Query(50.0, description="Минимальный процент совпадения"),
    limit: int = Query(20, description="Максимальное количество результатов"),
    db: AsyncSession = Depends(get_db)
):
    """Поиск строк с процентом совпадения. Для текстовых запросов использует AI, для кодов - обычный поиск"""
    try:
        if not query or not query.strip():
            return []
        
        query = query.strip()
        result = await db.execute(select(ProductMapping))
        all_mappings = result.scalars().all()
        
        search_results = []
        
        # Определяем, это текст или код
        use_ai = is_text_query(query)
        
        # Если это текст - используем AI-поиск
        if use_ai:
            ai_match = None
            try:
                ai_match = await ai_interpret_text(query, all_mappings, db)
            except Exception as e:
                logger.warning(f"Ошибка AI-поиска для '{query}': {e}")
                ai_match = None
            
            if ai_match and ai_match.get('match_score', 0) >= min_score:
                mapping = ai_match['mapping']
                search_results.append({
                    'mapping': mapping,
                    'match_score': round(ai_match['match_score'], 2),
                    'matched_fields': ['ai_match'] if ai_match.get('is_ai_match') else []
                })
        
        # Если AI не нашел или это код - используем обычный поиск
        if not search_results:
            for mapping in all_mappings:
                scores = []
                matched_fields = []
                
                # Проверяем все поля (старые и новые)
                fields_to_check = {
                    'code_1c': mapping.code_1c,
                    'bortlanger': mapping.bortlanger,
                    'epiroc': mapping.epiroc,
                    'almazgeobur': mapping.almazgeobur,
                    # Новые базовые поля
                    'article_bl': mapping.article_bl,
                    'article_agb': mapping.article_agb,
                    'variant_1': mapping.variant_1,
                    'variant_2': mapping.variant_2,
                    'variant_3': mapping.variant_3,
                    'variant_4': mapping.variant_4,
                    'variant_5': mapping.variant_5,
                    'variant_6': mapping.variant_6,
                    'variant_7': mapping.variant_7,
                    'variant_8': mapping.variant_8,
                    'unit': mapping.unit,
                    'code': mapping.code,
                    'nomenclature_agb': mapping.nomenclature_agb,
                    'packaging': mapping.packaging,
                }
                
                # Проверяем конкурентов
                if mapping.competitors:
                    for comp_name, comp_value in mapping.competitors.items():
                        if comp_value:
                            fields_to_check[comp_name] = comp_value
                
                for field_name, field_value in fields_to_check.items():
                    if field_value:
                        score = calculate_similarity(query, str(field_value))
                        if score > 0:
                            scores.append(score)
                            if score >= min_score:
                                matched_fields.append(field_name)
                
                if scores:
                    max_score = max(scores)
                    if max_score >= min_score:
                        search_results.append({
                            'mapping': mapping,
                            'match_score': round(max_score, 2),
                            'matched_fields': matched_fields
                        })
    
        # Сортируем по проценту совпадения (по убыванию)
        search_results.sort(key=lambda x: x['match_score'], reverse=True)
        
        # Ограничиваем количество результатов
        search_results = search_results[:limit]
        
        return [
            ProductMappingSearchResponse(
                mapping=ProductMappingResponse.model_validate(item['mapping']),
                match_score=item['match_score'],
                matched_fields=item['matched_fields']
            )
            for item in search_results
        ]
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Ошибка при поиске: {str(e)}")

@app.get("/api/mappings/{mapping_id}", response_model=ProductMappingResponse)
async def get_mapping(mapping_id: int, db: AsyncSession = Depends(get_db)):
    """Получение конкретной строки"""
    result = await db.execute(select(ProductMapping).where(ProductMapping.id == mapping_id))
    mapping = result.scalar_one_or_none()
    if not mapping:
        raise HTTPException(status_code=404, detail="Mapping not found")
    return mapping

@app.put("/api/mappings/{mapping_id}", response_model=ProductMappingResponse)
async def update_mapping(
    mapping_id: int,
    mapping: ProductMappingCreate,
    db: AsyncSession = Depends(get_db)
):
    """Обновление строки таблицы"""
    result = await db.execute(select(ProductMapping).where(ProductMapping.id == mapping_id))
    db_mapping = result.scalar_one_or_none()
    if not db_mapping:
        raise HTTPException(status_code=404, detail="Mapping not found")
    
    # Обновляем старые поля
    db_mapping.code_1c = normalize_field(mapping.code_1c)
    db_mapping.bortlanger = normalize_field(mapping.bortlanger)
    db_mapping.epiroc = normalize_field(mapping.epiroc)
    db_mapping.almazgeobur = normalize_field(mapping.almazgeobur)
    if mapping.competitors is not None:
        db_mapping.competitors = mapping.competitors
    
    # Обновляем новые базовые поля
    db_mapping.article_bl = normalize_field(mapping.article_bl)
    db_mapping.article_agb = normalize_field(mapping.article_agb)
    db_mapping.variant_1 = normalize_field(mapping.variant_1)
    db_mapping.variant_2 = normalize_field(mapping.variant_2)
    db_mapping.variant_3 = normalize_field(mapping.variant_3)
    db_mapping.variant_4 = normalize_field(mapping.variant_4)
    db_mapping.variant_5 = normalize_field(mapping.variant_5)
    db_mapping.variant_6 = normalize_field(mapping.variant_6)
    db_mapping.variant_7 = normalize_field(mapping.variant_7)
    db_mapping.variant_8 = normalize_field(mapping.variant_8)
    db_mapping.unit = normalize_field(mapping.unit)
    db_mapping.code = normalize_field(mapping.code)
    db_mapping.nomenclature_agb = normalize_field(mapping.nomenclature_agb)
    db_mapping.packaging = normalize_field(mapping.packaging)
    
    await db.commit()
    await db.refresh(db_mapping)
    return db_mapping

@app.delete("/api/mappings/{mapping_id}")
async def delete_mapping(mapping_id: int, db: AsyncSession = Depends(get_db)):
    """Удаление строки таблицы"""
    result = await db.execute(select(ProductMapping).where(ProductMapping.id == mapping_id))
    mapping = result.scalar_one_or_none()
    if not mapping:
        raise HTTPException(status_code=404, detail="Mapping not found")
    await db.delete(mapping)
    await db.commit()
    return {"message": "Mapping deleted"}

@app.post("/api/mappings/upload")
async def upload_mapping_file(
    file: UploadFile = File(...),
    use_ai: bool = Query(True, description="Использовать AI-обработку"),
    db: AsyncSession = Depends(get_db)
):
    """Загрузка файла с интеллектуальным распознаванием и сопоставлением с таблицей соответствий"""
    file_path = None
    try:
        logger.info(f"Начало загрузки файла: {file.filename}, тип: {file.content_type}")
        # Сохраняем файл
        if not file.filename:
            raise HTTPException(status_code=400, detail="Имя файла не указано")
        
        file_bytes = await file.read()
        if not file_bytes or len(file_bytes) == 0:
            logger.error("Попытка загрузить пустой файл")
            raise HTTPException(status_code=400, detail="Файл пуст")
        
        logger.info(f"Размер файла: {len(file_bytes)} байт ({len(file_bytes) / (1024 * 1024):.2f} МБ)")
        
        # Проверка размера файла
        if len(file_bytes) > Config.MAX_FILE_SIZE:
            max_size_mb = Config.MAX_FILE_SIZE / (1024 * 1024)
            file_size_mb = len(file_bytes) / (1024 * 1024)
            logger.warning(f"Файл превышает лимит: {file_size_mb:.2f} МБ > {max_size_mb} МБ")
            raise HTTPException(
                status_code=400, 
                detail=f"Файл слишком большой. Размер файла: {file_size_mb:.2f} МБ. Максимальный размер: {max_size_mb} МБ"
            )
        
        logger.info("Сохранение файла...")
        file_path = await file_processor.save_file(file_bytes, file.filename)
        if not file_path:
            logger.error("Не удалось сохранить файл")
            raise HTTPException(status_code=500, detail="Не удалось сохранить файл")
        logger.info(f"Файл сохранен: {file_path}")
        
        # Получаем все записи из таблицы соответствий
        logger.info("Загрузка всех сопоставлений из базы данных...")
        try:
            result = await db.execute(select(ProductMapping))
            all_mappings = result.scalars().all()
            logger.info(f"Загружено {len(all_mappings)} сопоставлений из базы данных")
        except Exception as e:
            logger.error(f"Ошибка при загрузке сопоставлений: {e}")
            import traceback
            logger.error(traceback.format_exc())
            raise HTTPException(status_code=500, detail=f"Ошибка при загрузке данных из базы: {str(e)}")
        
        def normalize_key(value) -> Optional[str]:
            if value is None:
                return None
            key = str(value).strip().lower()
            return key if key else None

        def build_mapping_indexes(mappings: List[ProductMapping]):
            variant_map = {}
            article_bl_map = {}
            article_agb_map = {}
            nomenclature_map = {}
            competitor_map = {}

            for mapping in mappings:
                variants = [
                    mapping.variant_1, mapping.variant_2, mapping.variant_3, mapping.variant_4,
                    mapping.variant_5, mapping.variant_6, mapping.variant_7, mapping.variant_8
                ]
                for variant in variants:
                    key = normalize_key(variant)
                    if key and key not in variant_map:
                        variant_map[key] = mapping

                key_bl = normalize_key(mapping.article_bl)
                if key_bl and key_bl not in article_bl_map:
                    article_bl_map[key_bl] = mapping

                key_agb = normalize_key(mapping.article_agb)
                if key_agb and key_agb not in article_agb_map:
                    article_agb_map[key_agb] = mapping

                key_nom = normalize_key(mapping.nomenclature_agb)
                if key_nom and key_nom not in nomenclature_map:
                    nomenclature_map[key_nom] = mapping

                competitors = mapping.competitors
                try:
                    if isinstance(competitors, dict):
                        values = competitors.values()
                    elif isinstance(competitors, list):
                        values = competitors
                    elif isinstance(competitors, str):
                        values = [competitors]
                    else:
                        values = []
                    for value in values:
                        key = normalize_key(value)
                        if key and key not in competitor_map:
                            competitor_map[key] = mapping
                except Exception:
                    pass

            return variant_map, article_bl_map, article_agb_map, nomenclature_map, competitor_map

        def build_match(mapping: ProductMapping, recognized_text: str, matched_field: str, matched_value: str, score: float = 100.0):
            return {
                'recognized_text': recognized_text,
                'mapping_id': mapping.id,
                'match_score': round(score, 2),
                'matched_field': matched_field,
                'matched_value': matched_value,
                'is_ai_match': False,
                'is_confirmed': False,
                'mapping': {
                    'id': mapping.id,
                    'article_bl': mapping.article_bl,
                    'article_agb': mapping.article_agb,
                    'variant_1': mapping.variant_1,
                    'variant_2': mapping.variant_2,
                    'variant_3': mapping.variant_3,
                    'variant_4': mapping.variant_4,
                    'variant_5': mapping.variant_5,
                    'variant_6': mapping.variant_6,
                    'variant_7': mapping.variant_7,
                    'variant_8': mapping.variant_8,
                    'unit': mapping.unit,
                    'code': mapping.code,
                    'nomenclature_agb': mapping.nomenclature_agb,
                    'packaging': mapping.packaging,
                }
            }

        variant_map, article_bl_map, article_agb_map, nomenclature_map, competitor_map = build_mapping_indexes(all_mappings)
        
        # Результаты распознавания и сопоставления
        # Включаем все обработанные строки, даже если ничего не найдено
        recognition_results = []
        all_processed_items = []  # Все обработанные элементы для отчета
        lines = None  # Инициализируем переменную для не-Excel файлов
        
        # Если это Excel файл - используем интеллектуальный анализ структуры
        if file.content_type in [
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            'application/vnd.ms-excel',
            'application/octet-stream'
        ] or (file.filename and file.filename.lower().endswith(('.xlsx', '.xls', '.csv'))):
            try:
                workbook = openpyxl.load_workbook(file_path, data_only=True)
                
                # Анализируем структуру файла с помощью AI (опционально)
                structure = None
                if use_ai:
                    try:
                        structure = await ai_analyze_excel_structure(file_path)
                    except Exception as e:
                        logger.warning(f"Ошибка AI-анализа структуры Excel: {e}")
                        structure = None  # Продолжаем без AI-анализа
                
                # Обрабатываем каждый лист
                for sheet_name in workbook.sheetnames:
                    sheet = workbook[sheet_name]
                    
                    # Определяем столбцы для поиска
                    # ПРИОРИТЕТ: ищем столбец "наименование" или "номенклатура"
                    article_col = None
                    nomenclature_col = None
                    header_row = 1
                    
                    # СНАЧАЛА ищем наименование/номенклатуру по заголовкам (приоритет ручному поиску)
                    # Ищем заголовки в первых строках
                    for row_idx in range(1, min(5, sheet.max_row + 1)):
                        row = sheet[row_idx]
                        for col_idx, cell in enumerate(row, start=1):
                            cell_value = str(cell.value).lower() if cell.value else ''
                            # Приоритет столбцу наименование/номенклатура
                            if any(keyword in cell_value for keyword in ['номенклатура', 'наименование', 'название', 'name', 'nomenclature', 'наимен']):
                                nomenclature_col = col_idx
                                header_row = row_idx
                                break
                            elif not nomenclature_col and any(keyword in cell_value for keyword in ['артикул', 'номер', 'код', 'article', 'number']):
                                article_col = col_idx
                                header_row = row_idx
                        if nomenclature_col:
                            break
                    
                    # Если не нашли вручную, используем структуру от AI
                    if not nomenclature_col and not article_col and structure:
                        nomenclature_col = structure.get('nomenclature_column')
                        article_col = structure.get('article_column')
                        if structure.get('header_row'):
                            header_row = structure.get('header_row', 1)
                    
                    # Обрабатываем строки данных
                    for row_idx, row in enumerate(sheet.iter_rows(min_row=header_row + 1, values_only=True), start=header_row + 1):
                        # Извлекаем значение из нужного столбца
                        # ПРИОРИТЕТ: сначала наименование, потом код/артикул
                        search_value = None
                        search_article = None
                        is_nomenclature = False
                        
                        # Сначала ищем наименование
                        if nomenclature_col:
                            col_idx = nomenclature_col - 1  # openpyxl использует 0-based индексы для values_only
                            if col_idx < len(row) and row[col_idx]:
                                search_value = str(row[col_idx]).strip()
                                is_nomenclature = True
                        
                        # Параллельно читаем артикул, если есть столбец
                        if article_col:
                            col_idx = article_col - 1
                            if col_idx < len(row) and row[col_idx]:
                                search_article = str(row[col_idx]).strip()

                        # Если нет наименования, используем артикул как строку запроса
                        if not search_value and search_article:
                            search_value = search_article
                            is_nomenclature = False
                        
                        if not search_value or len(search_value) < 2:
                            continue
                        
                        combined_query = f"{search_article} {search_value}".strip() if search_article else search_value
                        parsed_query = parse_query(combined_query)
                        query_article = search_article or parsed_query.get('article')
                        query_nomenclature = search_value if is_nomenclature else (parsed_query.get('nomenclature') or search_value)

                        # Сохраняем что искали
                        processed_item = {
                            'recognized_text': search_value,
                            'query_article': query_article,
                            'query_nomenclature': query_nomenclature,
                            'mapping_id': None,
                            'match_score': None,
                            'matched_field': None,
                            'matched_value': None,
                            'mapping': None,
                            'response_nomenclature': None,
                            'response_article_agb': None,
                            'response_article_bl': None,
                            'is_ai_match': False,
                            'is_confirmed': False
                        }
                        
                        # Ищем совпадения
                        best_match = None
                        best_score = 0.0
                        # Быстрый точный поиск без AI
                        if not use_ai:
                            normalized = normalize_key(search_value)
                            if is_nomenclature and normalized and normalized in nomenclature_map:
                                mapping = nomenclature_map[normalized]
                                best_match = build_match(mapping, search_value, 'nomenclature_exact', search_value, 100.0)
                                best_score = 100.0
                            elif not is_nomenclature:
                                parsed = parse_query(combined_query)
                                query_article = normalize_key(parsed['article']) if parsed.get('article') else None
                                if query_article:
                                    if query_article in variant_map:
                                        mapping = variant_map[query_article]
                                        best_match = build_match(mapping, search_value, 'variant_match', query_article, 100.0)
                                        best_score = 100.0
                                    elif query_article in article_bl_map:
                                        mapping = article_bl_map[query_article]
                                        best_match = build_match(mapping, search_value, 'article_bl', query_article, 100.0)
                                        best_score = 100.0
                                    elif query_article in article_agb_map:
                                        mapping = article_agb_map[query_article]
                                        best_match = build_match(mapping, search_value, 'article_agb', query_article, 100.0)
                                        best_score = 100.0
                                    elif query_article in competitor_map:
                                        mapping = competitor_map[query_article]
                                        best_match = build_match(mapping, search_value, 'competitor', query_article, 100.0)
                                        best_score = 100.0
                                elif normalized and normalized in nomenclature_map:
                                    mapping = nomenclature_map[normalized]
                                    best_match = build_match(mapping, search_value, 'nomenclature_exact', search_value, 100.0)
                                    best_score = 100.0

                        # Используем AI-поиск ТОЛЬКО для наименований (опционально)
                        if use_ai and is_nomenclature:
                            ai_match = None
                            try:
                                ai_match = await ai_interpret_text(search_value, all_mappings, db)
                            except Exception as e:
                                logger.warning(f"Ошибка AI-поиска для '{search_value}': {e}")
                                ai_match = None
                            
                            if ai_match and ai_match.get('match_score', 0) > best_score:
                                best_score = ai_match['match_score']
                                mapping = ai_match['mapping']
                                best_match = {
                                    'recognized_text': search_value,
                                    'mapping_id': mapping.id,
                                    'match_score': round(best_score, 2),
                                    'matched_field': 'ai_match',
                                    'matched_value': search_value,
                                    'is_ai_match': True,
                                    'is_confirmed': ai_match.get('is_confirmed', False),
                                    'mapping': {
                                        'id': mapping.id,
                                        'article_bl': mapping.article_bl,
                                        'article_agb': mapping.article_agb,
                                        'variant_1': mapping.variant_1,
                                        'variant_2': mapping.variant_2,
                                        'variant_3': mapping.variant_3,
                                        'variant_4': mapping.variant_4,
                                        'variant_5': mapping.variant_5,
                                        'variant_6': mapping.variant_6,
                                        'variant_7': mapping.variant_7,
                                        'variant_8': mapping.variant_8,
                                        'unit': mapping.unit,
                                        'code': mapping.code,
                                        'nomenclature_agb': mapping.nomenclature_agb,
                                        'packaging': mapping.packaging,
                                    }
                                }
                        
                        # Если AI не нашел или это код/артикул, используем новый алгоритм поиска с приоритетом
                        if use_ai and (not best_match or (is_nomenclature and best_score < 50)):
                            # Парсим запрос для извлечения артикула и наименования
                            parsed = parse_query(combined_query)
                            query_article = parsed['article']
                            query_nomenclature = parsed['nomenclature'] if not is_nomenclature else search_value
                            
                            # Если есть артикул - используем поиск с приоритетом
                            if query_article:
                                found_mapping = find_mapping_by_priority(query_article, query_nomenclature, all_mappings)
                                if found_mapping:
                                    best_score = 100.0  # Точное совпадение по артикулу
                                    best_match = {
                                        'recognized_text': search_value,
                                        'mapping_id': found_mapping.id,
                                        'match_score': 100.0,
                                        'matched_field': 'article_match',
                                        'matched_value': query_article,
                                        'mapping': {
                                            'id': found_mapping.id,
                                            'article_bl': found_mapping.article_bl,
                                            'article_agb': found_mapping.article_agb,
                                            'variant_1': found_mapping.variant_1,
                                            'variant_2': found_mapping.variant_2,
                                            'variant_3': found_mapping.variant_3,
                                            'variant_4': found_mapping.variant_4,
                                            'variant_5': found_mapping.variant_5,
                                            'variant_6': found_mapping.variant_6,
                                            'variant_7': found_mapping.variant_7,
                                            'variant_8': found_mapping.variant_8,
                                            'unit': found_mapping.unit,
                                            'code': found_mapping.code,
                                            'nomenclature_agb': found_mapping.nomenclature_agb,
                                            'packaging': found_mapping.packaging,
                                        }
                                    }
                            
                            # Если не нашли по артикулу, используем поиск по наименованию
                            if not best_match and (query_nomenclature or is_nomenclature):
                                nom_result = find_mapping_by_nomenclature(query_nomenclature or search_value, all_mappings)
                                if nom_result:
                                    found_mapping, nom_score = nom_result
                                    if nom_score > best_score:
                                        best_score = nom_score
                                        best_match = {
                                            'recognized_text': search_value,
                                            'mapping_id': found_mapping.id,
                                            'match_score': round(nom_score, 2),
                                            'matched_field': 'nomenclature_match',
                                            'matched_value': found_mapping.nomenclature_agb,
                                            'mapping': {
                                                'id': found_mapping.id,
                                                'article_bl': found_mapping.article_bl,
                                                'article_agb': found_mapping.article_agb,
                                                'variant_1': found_mapping.variant_1,
                                                'variant_2': found_mapping.variant_2,
                                                'variant_3': found_mapping.variant_3,
                                                'variant_4': found_mapping.variant_4,
                                                'variant_5': found_mapping.variant_5,
                                                'variant_6': found_mapping.variant_6,
                                                'variant_7': found_mapping.variant_7,
                                                'variant_8': found_mapping.variant_8,
                                                'unit': found_mapping.unit,
                                                'code': found_mapping.code,
                                                'nomenclature_agb': found_mapping.nomenclature_agb,
                                                'packaging': found_mapping.packaging,
                                            }
                                        }
                            
                            # Если все еще не нашли, используем старый алгоритм как fallback
                            if not best_match:
                                for mapping in all_mappings:
                                    fields_to_check = [
                                        ('article_bl', mapping.article_bl),
                                        ('article_agb', mapping.article_agb),
                                        ('variant_1', mapping.variant_1),
                                        ('variant_2', mapping.variant_2),
                                        ('variant_3', mapping.variant_3),
                                        ('variant_4', mapping.variant_4),
                                        ('variant_5', mapping.variant_5),
                                        ('variant_6', mapping.variant_6),
                                        ('variant_7', mapping.variant_7),
                                        ('variant_8', mapping.variant_8),
                                        ('code', mapping.code),
                                        ('nomenclature_agb', mapping.nomenclature_agb),
                                ]
                                
                                for field_name, field_value in fields_to_check:
                                    if field_value:
                                        score = calculate_similarity(search_value, str(field_value))
                                        if score > best_score:
                                            best_score = score
                                            best_match = {
                                                'recognized_text': search_value,
                                                'mapping_id': mapping.id,
                                                'match_score': round(score, 2),
                                                'matched_field': field_name,
                                                'matched_value': field_value,
                                                'mapping': {
                                                    'id': mapping.id,
                                                    'article_bl': mapping.article_bl,
                                                    'article_agb': mapping.article_agb,
                                                    'variant_1': mapping.variant_1,
                                                    'variant_2': mapping.variant_2,
                                                    'variant_3': mapping.variant_3,
                                                    'variant_4': mapping.variant_4,
                                                    'variant_5': mapping.variant_5,
                                                    'variant_6': mapping.variant_6,
                                                    'variant_7': mapping.variant_7,
                                                    'variant_8': mapping.variant_8,
                                                    'unit': mapping.unit,
                                                    'code': mapping.code,
                                                    'nomenclature_agb': mapping.nomenclature_agb,
                                                    'packaging': mapping.packaging,
                                                }
                                            }
                        
                        # Обновляем processed_item с результатом поиска
                        if best_match:
                            processed_item.update(best_match)
                            mapping = processed_item.get('mapping') or {}
                            processed_item['response_nomenclature'] = mapping.get('nomenclature_agb') or ''
                            processed_item['response_article_agb'] = mapping.get('article_agb') or ''
                            processed_item['response_article_bl'] = mapping.get('article_bl') or ''
                            recognition_results.append(processed_item)
                        else:
                            # Если ничего не найдено, все равно добавляем в список
                            processed_item['matched_value'] = 'Не найдено'
                            processed_item['response_nomenclature'] = 'Не найдено'
                            processed_item['response_article_agb'] = ''
                            processed_item['response_article_bl'] = ''
                        
                        # Добавляем в общий список всех обработанных элементов
                        all_processed_items.append(processed_item)
                
            except Exception as e:
                logger.error(f"Ошибка при обработке Excel: {e}")
                import traceback
                error_traceback = traceback.format_exc()
                logger.error(f"Traceback: {error_traceback}")
                # Fallback на обычную обработку
                logger.info("Попытка fallback обработки файла...")
                try:
                    extracted_text = await file_processor.process_file(file_path, file.content_type)
                    if not extracted_text or not extracted_text.strip():
                        raise HTTPException(status_code=400, detail="Не удалось извлечь текст из файла")
                    lines = [line.strip() for line in extracted_text.split('\n') if line.strip()]
                    logger.info(f"Fallback обработка успешна, извлечено {len(lines)} строк")
                except Exception as fallback_error:
                    logger.error(f"Ошибка при fallback обработке: {fallback_error}")
                    raise HTTPException(status_code=500, detail=f"Ошибка при обработке файла: {str(fallback_error)}")
        else:
            # Для других типов файлов используем обычную обработку
            logger.info(f"Обработка файла типа: {file.content_type}")
            try:
                extracted_text = await file_processor.process_file(file_path, file.content_type)
                if not extracted_text or not extracted_text.strip():
                    logger.error("Не удалось извлечь текст из файла")
                    raise HTTPException(status_code=400, detail="Не удалось извлечь текст из файла")

                lines = [line.strip() for line in extracted_text.split('\n') if line.strip()]
                logger.info(f"Извлечено {len(lines)} строк из файла")
                logger.info(f"Извлечено {len(lines)} строк из файла")
            except HTTPException:
                raise
            except Exception as e:
                logger.error(f"Ошибка при обработке файла: {e}")
                import traceback
                logger.error(traceback.format_exc())
                raise HTTPException(status_code=500, detail=f"Ошибка при обработке файла: {str(e)}")
        
        # Для не-Excel файлов обрабатываем построчно
        # Проверяем, были ли обработаны строки из Excel
        excel_processed = len(all_processed_items) > 0
        
        if not excel_processed and lines:
            for line in lines:
                if not line or len(line) < 2:
                    continue
                
                # Сохраняем что искали
                parsed_query = parse_query(line)
                query_article = parsed_query.get('article')
                query_nomenclature = parsed_query.get('nomenclature') or line

                processed_item = {
                    'recognized_text': line,
                    'query_article': query_article,
                    'query_nomenclature': query_nomenclature,
                    'mapping_id': None,
                    'match_score': None,
                    'matched_field': None,
                    'matched_value': None,
                    'mapping': None,
                    'response_nomenclature': None,
                    'response_article_agb': None,
                    'response_article_bl': None,
                    'is_ai_match': False,
                    'is_confirmed': False
                }
                
                best_match = None
                best_score = 0.0
                
                # Быстрый точный поиск без AI
                if not use_ai:
                    normalized = normalize_key(line)
                    parsed = parse_query(line)
                    query_article = normalize_key(parsed['article']) if parsed.get('article') else None
                    query_nomenclature = normalize_key(parsed['nomenclature']) if parsed.get('nomenclature') else None

                    if query_article:
                        if query_article in variant_map:
                            mapping = variant_map[query_article]
                            best_match = build_match(mapping, line, 'variant_match', query_article, 100.0)
                            best_score = 100.0
                        elif query_article in article_bl_map:
                            mapping = article_bl_map[query_article]
                            best_match = build_match(mapping, line, 'article_bl', query_article, 100.0)
                            best_score = 100.0
                        elif query_article in article_agb_map:
                            mapping = article_agb_map[query_article]
                            best_match = build_match(mapping, line, 'article_agb', query_article, 100.0)
                            best_score = 100.0
                        elif query_article in competitor_map:
                            mapping = competitor_map[query_article]
                            best_match = build_match(mapping, line, 'competitor', query_article, 100.0)
                            best_score = 100.0

                    if not best_match:
                        exact_nom = query_nomenclature or normalized
                        if exact_nom and exact_nom in nomenclature_map:
                            mapping = nomenclature_map[exact_nom]
                            best_match = build_match(mapping, line, 'nomenclature_exact', exact_nom, 100.0)
                            best_score = 100.0

                # AI-поиск для каждой строки (опционально)
                ai_match = None
                if use_ai:
                    try:
                        ai_match = await ai_interpret_text(line, all_mappings, db)
                    except Exception as e:
                        logger.warning(f"Ошибка AI-поиска для '{line}': {e}")
                        ai_match = None
                
                if ai_match and ai_match.get('match_score', 0) > best_score:
                    best_score = ai_match['match_score']
                    mapping = ai_match['mapping']
                    best_match = {
                        'recognized_text': line,
                        'mapping_id': mapping.id,
                        'match_score': round(best_score, 2),
                        'matched_field': 'ai_match',
                        'matched_value': line,
                        'is_ai_match': True,
                        'is_confirmed': ai_match.get('is_confirmed', False),
                        'mapping': {
                            'id': mapping.id,
                            'article_bl': mapping.article_bl,
                            'article_agb': mapping.article_agb,
                            'variant_1': mapping.variant_1,
                            'variant_2': mapping.variant_2,
                            'variant_3': mapping.variant_3,
                            'variant_4': mapping.variant_4,
                            'variant_5': mapping.variant_5,
                            'variant_6': mapping.variant_6,
                            'variant_7': mapping.variant_7,
                            'variant_8': mapping.variant_8,
                            'unit': mapping.unit,
                            'code': mapping.code,
                            'nomenclature_agb': mapping.nomenclature_agb,
                            'packaging': mapping.packaging,
                        }
                    }
                
                # Если AI не нашел или результат слабый (менее 50%), используем новый алгоритм поиска
                if use_ai and (not best_match or best_score < 50):
                    # Парсим запрос для извлечения артикула и наименования
                    parsed = parse_query(line)
                    query_article = parsed['article']
                    query_nomenclature = parsed['nomenclature']
                    
                    # Если есть артикул - используем поиск с приоритетом
                    if query_article:
                        found_mapping = find_mapping_by_priority(query_article, query_nomenclature, all_mappings)
                        if found_mapping:
                            best_score = 100.0  # Точное совпадение по артикулу
                            best_match = {
                                'recognized_text': line,
                                'mapping_id': found_mapping.id,
                                'match_score': 100.0,
                                'matched_field': 'article_match',
                                'matched_value': query_article,
                                'is_ai_match': False,
                                'is_confirmed': False,
                                'mapping': {
                                    'id': found_mapping.id,
                                    'article_bl': found_mapping.article_bl,
                                    'article_agb': found_mapping.article_agb,
                                    'variant_1': found_mapping.variant_1,
                                    'variant_2': found_mapping.variant_2,
                                    'variant_3': found_mapping.variant_3,
                                    'variant_4': found_mapping.variant_4,
                                    'variant_5': found_mapping.variant_5,
                                    'variant_6': found_mapping.variant_6,
                                    'variant_7': found_mapping.variant_7,
                                    'variant_8': found_mapping.variant_8,
                                    'unit': found_mapping.unit,
                                    'code': found_mapping.code,
                                    'nomenclature_agb': found_mapping.nomenclature_agb,
                                    'packaging': found_mapping.packaging,
                                }
                            }
                    
                    # Если не нашли по артикулу, используем поиск по наименованию
                    if not best_match and query_nomenclature:
                        nom_result = find_mapping_by_nomenclature(query_nomenclature, all_mappings)
                        if nom_result:
                            found_mapping, nom_score = nom_result
                            if nom_score > best_score:
                                best_score = nom_score
                                best_match = {
                                    'recognized_text': line,
                                    'mapping_id': found_mapping.id,
                                    'match_score': round(nom_score, 2),
                                    'matched_field': 'nomenclature_match',
                                    'matched_value': found_mapping.nomenclature_agb,
                                    'is_ai_match': False,
                                    'is_confirmed': False,
                                    'mapping': {
                                        'id': found_mapping.id,
                                        'article_bl': found_mapping.article_bl,
                                        'article_agb': found_mapping.article_agb,
                                        'variant_1': found_mapping.variant_1,
                                        'variant_2': found_mapping.variant_2,
                                        'variant_3': found_mapping.variant_3,
                                        'variant_4': found_mapping.variant_4,
                                        'variant_5': found_mapping.variant_5,
                                        'variant_6': found_mapping.variant_6,
                                        'variant_7': found_mapping.variant_7,
                                        'variant_8': found_mapping.variant_8,
                                        'unit': found_mapping.unit,
                                        'code': found_mapping.code,
                                        'nomenclature_agb': found_mapping.nomenclature_agb,
                                        'packaging': found_mapping.packaging,
                                    }
                                }
                    
                    # Если все еще не нашли, используем старый алгоритм как fallback
                    if use_ai and not best_match:
                        for mapping in all_mappings:
                            # Проверяем все поля
                            fields_to_check = [
                                ('article_bl', mapping.article_bl),
                                ('article_agb', mapping.article_agb),
                                ('variant_1', mapping.variant_1),
                                ('variant_2', mapping.variant_2),
                                ('variant_3', mapping.variant_3),
                                ('variant_4', mapping.variant_4),
                                ('variant_5', mapping.variant_5),
                                ('variant_6', mapping.variant_6),
                                ('variant_7', mapping.variant_7),
                                ('variant_8', mapping.variant_8),
                                ('code', mapping.code),
                                ('nomenclature_agb', mapping.nomenclature_agb),
                            ]
                        
                        for field_name, field_value in fields_to_check:
                            if field_value:
                                score = calculate_similarity(line, str(field_value))
                                if score > best_score:
                                    best_score = score
                                    best_match = {
                                        'recognized_text': line,
                                        'mapping_id': mapping.id,
                                        'match_score': round(score, 2),
                                        'matched_field': field_name,
                                        'matched_value': field_value,
                                            'is_ai_match': False,
                                            'is_confirmed': False,
                                        'mapping': {
                                            'id': mapping.id,
                                            'article_bl': mapping.article_bl,
                                            'article_agb': mapping.article_agb,
                                            'variant_1': mapping.variant_1,
                                            'variant_2': mapping.variant_2,
                                            'variant_3': mapping.variant_3,
                                            'variant_4': mapping.variant_4,
                                            'variant_5': mapping.variant_5,
                                            'variant_6': mapping.variant_6,
                                            'variant_7': mapping.variant_7,
                                            'variant_8': mapping.variant_8,
                                            'unit': mapping.unit,
                                            'code': mapping.code,
                                            'nomenclature_agb': mapping.nomenclature_agb,
                                            'packaging': mapping.packaging,
                                        }
                                    }
                
                # Обновляем processed_item с результатом поиска
                if best_match:
                    processed_item.update(best_match)
                    mapping = processed_item.get('mapping') or {}
                    processed_item['response_nomenclature'] = mapping.get('nomenclature_agb') or ''
                    processed_item['response_article_agb'] = mapping.get('article_agb') or ''
                    processed_item['response_article_bl'] = mapping.get('article_bl') or ''
                    recognition_results.append(processed_item)
                else:
                    # Если ничего не найдено, все равно добавляем в список
                    processed_item['matched_value'] = 'Не найдено'
                    processed_item['response_nomenclature'] = 'Не найдено'
                    processed_item['response_article_agb'] = ''
                    processed_item['response_article_bl'] = ''
                
                # Добавляем в общий список всех обработанных элементов
                all_processed_items.append(processed_item)
        
        # Сохраняем результаты в сессию (можно использовать Redis или БД)
        # Пока сохраняем в файл временно
        recognized_count = len(all_processed_items)
        logger.info(f"Обработано элементов: {recognized_count}, найдено совпадений: {len(recognition_results)}")
        
        if recognized_count == 0:
            logger.error("Не удалось обработать файл - нет данных")
            raise HTTPException(status_code=400, detail="Не удалось обработать файл. Убедитесь, что файл содержит данные.")
        
        session_id = str(uuid.uuid4())
        results_file = os.path.join(Config.TEMP_DIR, f"results_{session_id}.json")
        os.makedirs(Config.TEMP_DIR, exist_ok=True)
        try:
            with open(results_file, 'w', encoding='utf-8') as f:
                json.dump(all_processed_items, f, ensure_ascii=False, indent=2)
            logger.info(f"Результаты сохранены в файл: {results_file}")
        except Exception as e:
            logger.error(f"Ошибка при сохранении результатов: {e}")
            # Продолжаем работу даже если не удалось сохранить в файл
        
        return {
            "message": f"Обработано {recognized_count} строк, найдено {len(recognition_results)} совпадений",
            "recognized_count": recognized_count,
            "matches_count": len(recognition_results),
            "results": all_processed_items,  # Возвращаем все результаты, включая "не найдено"
            "session_id": session_id
        }
        
    except HTTPException as e:
        logger.error(f"HTTPException при обработке файла: {e.detail}")
        raise
    except Exception as e:
        import traceback
        error_traceback = traceback.format_exc()
        logger.error(f"Критическая ошибка при обработке файла: {error_traceback}")
        error_detail = str(e)
        
        # Очищаем временный файл при ошибке
        if file_path:
            try:
                if os.path.exists(file_path):
                    os.unlink(file_path)
                    logger.info(f"Временный файл удален: {file_path}")
            except Exception as cleanup_error:
                logger.error(f"Ошибка при удалении временного файла: {cleanup_error}")
        
        # Возвращаем более подробную информацию об ошибке
        raise HTTPException(
            status_code=500, 
            detail=f"Ошибка при обработке файла: {error_detail}. Проверьте логи для подробностей."
        )

@app.post("/api/mappings/confirm")
async def confirm_mapping(
    recognized_text: str = Query(..., description="Распознанный текст"),
    mapping_id: int = Query(..., description="ID сопоставления"),
    match_score: float = Query(None, description="Процент совпадения"),
    db: AsyncSession = Depends(get_db)
):
    """Подтверждение сопоставления для использования в будущем"""
    try:
        # Проверяем, существует ли уже такое подтверждение
        existing = await db.execute(
            select(ConfirmedMapping).where(
                ConfirmedMapping.recognized_text == recognized_text,
                ConfirmedMapping.mapping_id == mapping_id
            )
        )
        confirmed = existing.scalar_one_or_none()
        
        if confirmed:
            # Увеличиваем счетчик подтверждений
            confirmed.user_confirmed += 1
            confirmed.match_score = match_score or confirmed.match_score
            confirmed.updated_at = datetime.utcnow()
        else:
            # Создаем новое подтверждение
            confirmed = ConfirmedMapping(
                recognized_text=recognized_text,
                mapping_id=mapping_id,
                match_score=match_score or 100.0,
                user_confirmed=1
            )
            db.add(confirmed)
        
        await db.commit()
        await db.refresh(confirmed)
        
        return {
            "message": "Сопоставление подтверждено",
            "confirmed_id": confirmed.id,
            "user_confirmed": confirmed.user_confirmed
        }
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Ошибка при подтверждении: {str(e)}")

@app.get("/api/mappings/upload/export/{session_id}")
async def export_recognition_results(session_id: str, background_tasks: BackgroundTasks):
    """Выгрузка результатов распознавания в Excel"""
    try:
        results_file = os.path.join(Config.TEMP_DIR, f"results_{session_id}.json")
        
        if not os.path.exists(results_file):
            raise HTTPException(status_code=404, detail="Результаты не найдены")
        
        # Загружаем результаты
        with open(results_file, 'r', encoding='utf-8') as f:
            results = json.load(f)
        
        # Создаем Excel файл
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Результаты распознавания"
        
        # Заголовки
        headers = [
            'Артикул запроса',
            'Наименование в запросе',
            'Наименование ответа',
            'Артикул нашей фирмы',
            'Артикул BL'
        ]
        
        ws.append(headers)
        
        # Данные
        for result in results:
            mapping = result.get('mapping') or {}
            # Обрабатываем случаи, когда mapping может быть None или пустым
            if not mapping:
                mapping = {}
            
            row = [
                result.get('query_article', '') or '',
                result.get('query_nomenclature', '') or '',
                result.get('response_nomenclature', '') or '',
                result.get('response_article_agb', '') or '',
                result.get('response_article_bl', '') or '',
            ]
            ws.append(row)
        
        # Сохраняем Excel файл в BytesIO для отправки через StreamingResponse
        excel_buffer = BytesIO()
        try:
            wb.save(excel_buffer)
            excel_buffer.seek(0)  # Перемещаем указатель в начало
            
            # Проверяем, что файл не пустой
            if excel_buffer.getvalue() == b'':
                raise Exception("Файл Excel не был создан или пуст")
        except Exception as e:
            excel_buffer.close()
            raise Exception(f"Ошибка при сохранении Excel файла: {str(e)}")
        
        # Используем StreamingResponse для более надежной отправки файла
        from urllib.parse import quote
        
        # Кодируем имя файла для правильной передачи в заголовках
        filename = f"results_{session_id}.xlsx"
        encoded_filename = quote(filename, safe='')
        
        def generate():
            try:
                # Читаем файл по частям
                chunk_size = 8192
                while True:
                    chunk = excel_buffer.read(chunk_size)
                    if not chunk:
                        break
                    yield chunk
            finally:
                excel_buffer.close()
        
        # Создаем StreamingResponse с правильными заголовками
        response = StreamingResponse(
            generate(),
            media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            headers={
                'Content-Disposition': f'attachment; filename="{filename}"; filename*=UTF-8\'\'{encoded_filename}',
                'Content-Type': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                'Cache-Control': 'no-cache, no-store, must-revalidate',
                'Pragma': 'no-cache',
                'Expires': '0'
            }
        )
        return response
        
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Ошибка при выгрузке: {str(e)}")

@app.post("/api/mappings/upload-confirmations")
async def upload_confirmations_file(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db)
):
    """Загрузка Excel файла с подтвержденными сопоставлениями для массового обновления"""
    try:
        # Проверяем, что это Excel файл
        if not (file.filename and file.filename.lower().endswith(('.xlsx', '.xls'))):
            raise HTTPException(status_code=400, detail="Поддерживаются только Excel файлы (.xlsx, .xls)")
        
        # Сохраняем файл
        file_bytes = await file.read()
        file_path = await file_processor.save_file(file_bytes, file.filename)
        
        # Загружаем Excel файл
        workbook = openpyxl.load_workbook(file_path, data_only=True)
        sheet = workbook.active
        
        # Ищем заголовки
        header_row = 1
        headers = {}
        for col_idx, cell in enumerate(sheet[header_row], start=1):
            cell_value = str(cell.value).lower() if cell.value else ''
            if 'распознанный' in cell_value or 'текст' in cell_value or 'что искалось' in cell_value:
                headers['recognized_text'] = col_idx
            elif 'id' in cell_value and 'соответствия' in cell_value or 'mapping_id' in cell_value:
                headers['mapping_id'] = col_idx
            elif 'совпадение' in cell_value or 'процент' in cell_value or 'match_score' in cell_value:
                headers['match_score'] = col_idx
        
        if 'recognized_text' not in headers or 'mapping_id' not in headers:
            raise HTTPException(
                status_code=400, 
                detail="Файл должен содержать колонки: 'Распознанный текст' (или 'Что искалось') и 'ID соответствия'"
            )
        
        # Обрабатываем строки
        confirmed_count = 0
        errors = []
        
        for row_idx, row in enumerate(sheet.iter_rows(min_row=header_row + 1, values_only=True), start=header_row + 1):
            try:
                # Получаем значения из нужных колонок
                recognized_text_col = headers['recognized_text'] - 1
                mapping_id_col = headers['mapping_id'] - 1
                match_score_col = headers.get('match_score', 0) - 1 if 'match_score' in headers else None
                
                if recognized_text_col >= len(row) or mapping_id_col >= len(row):
                    continue
                
                recognized_text = str(row[recognized_text_col]).strip() if row[recognized_text_col] else None
                mapping_id_str = str(row[mapping_id_col]).strip() if row[mapping_id_col] else None
                match_score = None
                
                if match_score_col is not None and match_score_col >= 0 and match_score_col < len(row):
                    try:
                        match_score = float(row[match_score_col]) if row[match_score_col] else None
                    except (ValueError, TypeError):
                        match_score = None
                
                if not recognized_text or not mapping_id_str:
                    continue
                
                # Парсим mapping_id
                try:
                    mapping_id = int(float(mapping_id_str))
                except (ValueError, TypeError):
                    errors.append(f"Строка {row_idx}: неверный ID соответствия '{mapping_id_str}'")
                    continue
                
                # Проверяем, существует ли mapping
                mapping_result = await db.execute(
                    select(ProductMapping).where(ProductMapping.id == mapping_id)
                )
                mapping = mapping_result.scalar_one_or_none()
                
                if not mapping:
                    errors.append(f"Строка {row_idx}: сопоставление с ID {mapping_id} не найдено")
                    continue
                
                # Создаем или обновляем подтверждение
                existing = await db.execute(
                    select(ConfirmedMapping).where(
                        ConfirmedMapping.recognized_text == recognized_text,
                        ConfirmedMapping.mapping_id == mapping_id
                    )
                )
                confirmed = existing.scalar_one_or_none()
                
                if confirmed:
                    confirmed.user_confirmed += 1
                    if match_score is not None:
                        confirmed.match_score = match_score
                    confirmed.updated_at = datetime.utcnow()
                else:
                    confirmed = ConfirmedMapping(
                        recognized_text=recognized_text,
                        mapping_id=mapping_id,
                        match_score=match_score or 100.0,
                        user_confirmed=1
                    )
                    db.add(confirmed)
                
                confirmed_count += 1
                
            except Exception as e:
                errors.append(f"Строка {row_idx}: ошибка обработки - {str(e)}")
                continue
        
        await db.commit()
        
        return {
            "message": f"Обработано подтверждений: {confirmed_count}",
            "confirmed_count": confirmed_count,
            "errors": errors[:10] if errors else [],  # Первые 10 ошибок
            "errors_count": len(errors)
        }
        
    except HTTPException:
        raise
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Ошибка при обработке файла: {str(e)}")

@app.post("/api/chat")
async def chat_with_ai(
    message: str = Query(..., description="Сообщение пользователя"),
    use_ai: bool = Query(True, description="Использовать AI для интерпретации запросов"),
    db: AsyncSession = Depends(get_db)
):
    """
    AI-чат с контекстом приложения.
    AI видит структуру базы данных, доступные функции и может отвечать на вопросы о приложении.
    """
    try:
        logger.info(f"Получен запрос в AI-чат: {message[:100]}")
        
        # Если в сообщении несколько строк/элементов — сопоставляем все с БД
        batch_answer = await try_batch_database_match(message, db)
        if batch_answer:
            return batch_answer

        # Пробуем найти ответ напрямую в БД (без LLM)
        db_answer = await try_database_answer(message, db, use_ai)
        if db_answer:
            return db_answer

        # Если AI отключен, возвращаем стандартное "не найдено" в требуемом формате
        if not use_ai:
            parsed = parse_query(message)
            return {
                "response": format_response_line(
                    parsed.get('article'),
                    parsed.get('nomenclature') or parsed.get('full_query') or message,
                    None
                ),
                "source": "db",
                "found": False
            }

        # Собираем контекст приложения
        app_context = await get_application_context(db)
        
        # Формируем системный промпт с контекстом
        system_prompt = f"""Ты - AI-помощник для системы сопоставления артикулов. 
Ты видишь весь контекст приложения и можешь отвечать на вопросы пользователей.

КОНТЕКСТ ПРИЛОЖЕНИЯ:
{app_context}

ДОСТУПНЫЕ ФУНКЦИИ:
1. Загрузка файлов (Excel, PDF, изображения) для распознавания артикулов
2. Поиск артикулов в базе данных по приоритету (variant_1-8, article_bl, article_agb)
3. Сопоставление распознанных артикулов с базой данных
4. Просмотр таблицы соответствий
5. Подтверждение сопоставлений

СТРУКТУРА БАЗЫ ДАННЫХ:
- product_mappings: таблица соответствий артикулов
  - article_bl: артикул BL
  - article_agb: артикул нашей фирмы
  - variant_1 до variant_8: варианты подбора (приоритетные для поиска)
  - nomenclature_agb: наименование
- confirmed_mappings: подтвержденные сопоставления
- processed_files: обработанные файлы

ПРАВИЛА ПОИСКА:
1. Сначала проверяются варианты подбора (variant_1-8) - это ПРИОРИТЕТ
2. Затем артикул BL (article_bl)
3. Затем артикул нашей фирмы (article_agb)
4. Если артикул не найден, используется поиск по наименованию

Отвечай на русском языке, будь полезным и информативным. Если не знаешь ответа, честно скажи об этом."""

        # Отправляем запрос в Polza.ai
        async with httpx.AsyncClient(timeout=60.0) as client:
            response = await client.post(
                f"{Config.POLZA_BASE_URL}/chat/completions",
                headers={
                    "Authorization": f"Bearer {Config.POLZA_API_KEY}",
                    "Content-Type": "application/json"
                },
                json={
                    "model": Config.POLZA_MODEL,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": message}
                    ],
                    "temperature": 0.7,
                    "max_tokens": 2000
                }
            )
            
            if response.status_code != 201:
                logger.error(f"Ошибка Polza.ai API: {response.status_code}, {response.text}")
                raise HTTPException(
                    status_code=500,
                    detail=f"Ошибка AI-сервиса: {response.status_code}"
                )
            
            result = response.json()
            
            # Извлекаем ответ
            if "choices" in result and len(result["choices"]) > 0:
                ai_response = result["choices"][0]["message"]["content"]
                logger.info(f"AI ответ получен: {len(ai_response)} символов")
                return {
                    "response": ai_response,
                    "model": Config.POLZA_MODEL,
                    "context_used": True
                }
            else:
                logger.error(f"Неожиданный формат ответа от Polza.ai: {result}")
                raise HTTPException(
                    status_code=500,
                    detail="Неожиданный формат ответа от AI-сервиса"
                )
                
    except httpx.HTTPError as e:
        logger.error(f"Ошибка HTTP при запросе к Polza.ai: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Ошибка соединения с AI-сервисом: {str(e)}"
        )
    except Exception as e:
        logger.error(f"Ошибка в AI-чате: {e}")
        import traceback
        logger.error(traceback.format_exc())
        raise HTTPException(
            status_code=500,
            detail=f"Ошибка при обработке запроса: {str(e)}"
        )

async def get_application_context(db: AsyncSession) -> str:
    """Собирает контекст приложения для AI"""
    try:
        context_parts = []
        
        # Статистика базы данных
        result = await db.execute(select(func.count(ProductMapping.id)))
        mappings_count = result.scalar() or 0
        
        result = await db.execute(select(func.count(ConfirmedMapping.id)))
        confirmed_count = result.scalar() or 0
        
        result = await db.execute(select(func.count(ProcessedFile.id)))
        files_count = result.scalar() or 0
        
        context_parts.append(f"СТАТИСТИКА:")
        context_parts.append(f"- Записей в таблице соответствий: {mappings_count}")
        context_parts.append(f"- Подтвержденных сопоставлений: {confirmed_count}")
        context_parts.append(f"- Обработанных файлов: {files_count}")
        
        # Примеры артикулов из базы (первые 5)
        if mappings_count > 0:
            result = await db.execute(
                select(ProductMapping)
                .limit(5)
            )
            sample_mappings = result.scalars().all()
            context_parts.append(f"\nПРИМЕРЫ ЗАПИСЕЙ ИЗ БАЗЫ:")
            for mapping in sample_mappings:
                example = f"  - ID {mapping.id}: "
                if mapping.article_agb:
                    example += f"артикул АГБ: {mapping.article_agb}, "
                if mapping.article_bl:
                    example += f"артикул BL: {mapping.article_bl}, "
                if mapping.nomenclature_agb:
                    example += f"наименование: {mapping.nomenclature_agb[:50]}"
                context_parts.append(example)
        
        return "\n".join(context_parts)
    except Exception as e:
        logger.warning(f"Ошибка при сборе контекста: {e}")
        return "Контекст недоступен"

async def try_database_answer(message: str, db: AsyncSession, use_ai: bool) -> Optional[dict]:
    """Быстрый поиск по БД для AI-помощника (ID/артикул/наименование)."""
    try:
        msg = (message or "").strip()
        if not msg:
            return None

        # Поиск по артикулу/наименованию
        parsed = parse_query(msg)
        query_article = parsed.get('article')
        query_nomenclature = parsed.get('nomenclature')

        result = await db.execute(select(ProductMapping))
        all_mappings = result.scalars().all()

        found_mapping = None
        if query_article:
            found_mapping = find_mapping_by_priority(query_article, query_nomenclature, all_mappings)

        if not found_mapping and query_nomenclature:
            nom_result = find_mapping_by_nomenclature(query_nomenclature, all_mappings)
            if nom_result:
                found_mapping = nom_result[0]

        # Если не нашли, пробуем AI-интерпретацию с опорой на БД
        if not found_mapping and use_ai:
            ai_match = await ai_interpret_text(msg, all_mappings, db)
            if ai_match and ai_match.get('mapping'):
                found_mapping = ai_match['mapping']

        return {
            "response": format_response_line(
                query_article,
                query_nomenclature or parsed.get('full_query') or msg,
                found_mapping
            ),
            "source": "db",
            "found": bool(found_mapping)
        }
    except Exception as e:
        logger.warning(f"Ошибка при поиске по БД в AI-чате: {e}")
    return None

def normalize_key(value) -> Optional[str]:
    if value is None:
        return None
    key = str(value).strip().lower()
    return key if key else None

def build_mapping_indexes(mappings: List[ProductMapping]):
    variant_map = {}
    article_bl_map = {}
    article_agb_map = {}
    nomenclature_map = {}
    competitor_map = {}

    for mapping in mappings:
        variants = [
            mapping.variant_1, mapping.variant_2, mapping.variant_3, mapping.variant_4,
            mapping.variant_5, mapping.variant_6, mapping.variant_7, mapping.variant_8
        ]
        for variant in variants:
            key = normalize_key(variant)
            if key and key not in variant_map:
                variant_map[key] = mapping

        key_bl = normalize_key(mapping.article_bl)
        if key_bl and key_bl not in article_bl_map:
            article_bl_map[key_bl] = mapping

        key_agb = normalize_key(mapping.article_agb)
        if key_agb and key_agb not in article_agb_map:
            article_agb_map[key_agb] = mapping

        key_nom = normalize_key(mapping.nomenclature_agb)
        if key_nom and key_nom not in nomenclature_map:
            nomenclature_map[key_nom] = mapping

        competitors = mapping.competitors
        try:
            if isinstance(competitors, dict):
                values = competitors.values()
            elif isinstance(competitors, list):
                values = competitors
            elif isinstance(competitors, str):
                values = [competitors]
            else:
                values = []
            for value in values:
                key = normalize_key(value)
                if key and key not in competitor_map:
                    competitor_map[key] = mapping
        except Exception:
            pass

    return variant_map, article_bl_map, article_agb_map, nomenclature_map, competitor_map

def match_line_with_db(line: str, indexes):
    variant_map, article_bl_map, article_agb_map, nomenclature_map, competitor_map = indexes
    parsed = parse_query(line)
    query_article = normalize_key(parsed.get('article'))
    query_nomenclature = normalize_key(parsed.get('nomenclature'))
    normalized = normalize_key(line)

    if query_article:
        if query_article in variant_map:
            return variant_map[query_article], 'variant_match', query_article, 100.0
        if query_article in article_bl_map:
            return article_bl_map[query_article], 'article_bl', query_article, 100.0
        if query_article in article_agb_map:
            return article_agb_map[query_article], 'article_agb', query_article, 100.0
        if query_article in competitor_map:
            return competitor_map[query_article], 'competitor', query_article, 100.0

    exact_nom = query_nomenclature or normalized
    if exact_nom and exact_nom in nomenclature_map:
        return nomenclature_map[exact_nom], 'nomenclature_exact', exact_nom, 100.0

    return None, None, None, None

async def try_batch_database_match(message: str, db: AsyncSession) -> Optional[dict]:
    """Сопоставляет список строк/артикулов с БД и возвращает таблицу."""
    try:
        if not message:
            return None

        raw = message.strip()
        if not raw:
            return None

        def is_query_line(line: str) -> bool:
            lowered = line.lower().strip()
            if not lowered or len(lowered) < 2:
                return False
            skip_prefixes = [
                "пример", "ответ", "алгоритм", "примечание", "файл",
                "ниже описана", "перед тобой", "моя задача", "задача",
                "наименование", "артикул", "вариант", "вот все", "правильный ответ"
            ]
            if any(lowered.startswith(prefix) for prefix in skip_prefixes):
                return False
            if lowered.endswith(":"):
                return False
            return True

        if '\n' in raw:
            items = [line.strip() for line in raw.splitlines() if is_query_line(line)]
        elif ';' in raw:
            items = [part.strip() for part in raw.split(';') if is_query_line(part)]
        else:
            items = [raw] if is_query_line(raw) else []

        if len(items) <= 1:
            return None

        result = await db.execute(select(ProductMapping))
        all_mappings = result.scalars().all()
        indexes = build_mapping_indexes(all_mappings)

        rows = []
        for idx, item in enumerate(items, start=1):
            parsed = parse_query(item)
            mapping, matched_field, matched_value, score = match_line_with_db(item, indexes)
            rows.append([
                str(idx),
                parsed.get('article') or '',
                parsed.get('nomenclature') or item,
                mapping.nomenclature_agb if mapping else 'Не найдено',
                mapping.article_agb if mapping else '',
                mapping.article_bl if mapping else ''
            ])

        header = ["#", "Артикул запроса", "Наименование в запросе", "Наименование ответа", "Артикул нашей фирмы", "Артикул BL"]
        table = "\n".join([
            f"| {' | '.join(header)} |",
            f"| {' | '.join(['---'] * len(header))} |",
            *[f"| {' | '.join(row)} |" for row in rows]
        ])

        return {
            "response": f"### Результаты сопоставления\n\n{table}",
            "source": "db",
            "found": True,
            "count": len(items)
        }
    except Exception as e:
        logger.warning(f"Ошибка при batch сопоставлении: {e}")
        return None

def format_response_line(query_article: Optional[str], query_nomenclature: Optional[str], mapping: Optional[ProductMapping]) -> str:
    """Формирует строку ответа в требуемом формате."""
    if mapping:
        answer_nomenclature = mapping.nomenclature_agb or ""
        answer_article_agb = mapping.article_agb or ""
        answer_article_bl = mapping.article_bl or ""
    else:
        answer_nomenclature = "Не найдено"
        answer_article_agb = ""
        answer_article_bl = ""

    return (
        f"{query_article or ''}; "
        f"{query_nomenclature or ''}; "
        f"{answer_nomenclature}; "
        f"{answer_article_agb}; "
        f"{answer_article_bl}"
    )

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)

