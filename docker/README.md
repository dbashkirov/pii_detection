# Тестовый стенд с LLM и фильтрацией персональных данных

Локальный стенд для тестирования политик обработки ПД в диалоге с языковой моделью. Все компоненты работают на машине — запросы и данные не покидают окружение.

## Архитектура

```
[Open WebUI  :3000]  ──►  [LiteLLM  :4000]  ──►  [Ollama  :11434]
                                  │
                    [Presidio guardrail]
                    (метки на весь запрос)
                                  │ HTTP  (Presidio REST API)
                          [pii-service  :5001]
                          HybridPIIDetector
                          (Presidio + spaCy NER)
```

| Сервис          | Роль                                                                 |
|-----------------|----------------------------------------------------------------------|
| **Open WebUI**  | Браузерный чат-интерфейс                                             |
| **LiteLLM**     | OpenAI-совместимый прокси с Presidio и нумерацией меток на весь запрос |
| **pii-service** | FastAPI-обёртка над `HybridPIIDetector`, реализует Presidio REST API |
| **Ollama**      | Локальный LLM-сервер (`gemma4:e4b` для чата, `gemma3:1b` для служебных задач) |
| **PostgreSQL**  | База данных LiteLLM UI — логи запросов, управление ключами           |

### Политика фильтрации

Словарь русской морфологии включён в образ LiteLLM, который собирает Docker Compose.
Режим псевдонимов включён по умолчанию. Для режима с нумерованными метками задайте
`PII_NAME_PSEUDONYMS=0` в окружении Compose и пересоздайте контейнер LiteLLM.

Для запросов Open WebUI с идентификаторами владельца и чата назначения компонентов
хранятся в SQLite на томе `name_registry`. Все воркеры одного шлюза должны видеть
один локальный файл `PII_NAME_REGISTRY` и использовать один стабильный
`LITELLM_MASTER_KEY`. В таблицу попадают ключевые хеши и занятые позиции банка.
TTL и лимит байтов действуют на кэш сообщений отдельно. Удаление тома или смена
ключа меняет привязки в старых чатах. При исчерпании класса только соответствующий
компонент получает непрозрачную метку. Без идентификаторов чата словарь действует
в пределах одного запроса.

Кэш анализа хранится в RAM каждого воркера. Ключ включает область чата и профиля
проверки, а также точный исходный текст. Для подтверждённого ответа ассистента
учитывается и цепочка предшествующих сообщений. Редактирование текста даёт другой
ключ. При смене модели или правил распознавания за прежним URL анализатора
перезапустите все воркеры гардрейла при переключении версии, чтобы очистить старые
результаты. Назначения псевдонимов в SQLite при этом сохраняются.

Дополнительные совпадения с подтверждёнными именами привязаны к позиции блока в ветке.
При обработке нового сообщения прежние реплики сохраняют свои решения. Для текстового
Chat Completions шлюз раскрывает подстановки по мере поступления дельт. Лимит кэша
и TTL применяются также к решениям о коротких формах.

Служебные вызовы WebUI с историей используют ту же входную политику до обрезки
истории шаблоном. Образ WebUI закреплён в `webui.Dockerfile`. Его адаптер отправляет
задачу на внутренний `PII_TASK_GATEWAY`, а LiteLLM вызывает выбранную служебную
модель с готовым промптом. Это работает и с внешним провайдером за LiteLLM.
Compose передаёт серверному адаптеру ключ шлюза. Для этой схемы WebUI и LiteLLM
обновляются совместно. Служебный маршрут обращается к шлюзу напрямую, что важно
для установок с индивидуальными ключами моделей. Адаптер проверяет права пользователя на модель. При подключённом к этой модели WebUI pipeline служебный маршрут возвращает 503 до отправки задачи, чтобы сохранить обязательность фильтра.

Сквозная проверка восьми служебных маршрутов выполняется в отдельном Compose-проекте
с настоящими обработчиками WebUI, LiteLLM и HTTP-заглушкой провайдера. Команда из
каталога `docker` возвращает код теста и останавливает оба тестовых сервиса.

```sh
docker compose -f tests/webui.compose.yml up --build --abort-on-container-exit --exit-code-from gateway
```

Задаётся в `docker/litellm_config.yaml` до запуска. Guardrail активен для обеих моделей.

| Значение  | Поведение                                                                                                                                                                                                   |
|-----------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `"MASK"` | Для однозначно разобранного русского ФИО шлюз подбирает склоняемый псевдоним. Остальные ПД и неоднозначные ФИО получают нумерованные метки. При возврате ответа шлюз раскрывает известные формы. |
| `"BLOCK"` | Запросы с ПД отклоняются (HTTP 400).                                                                                                                                                                        |

Каждый тип сущности настраивается независимо в `pii_entities_config`. Чтобы переключить все в режим блокировки — заменить все `"MASK"` на `"BLOCK"` в `config.yaml` и выполнить `docker compose restart litellm` (пересборка не нужна — файл смонтирован томом).

Обнаруживаемые типы: `NAME`, `ADDRESS`, `PHONE_NUMBER`, `EMAIL`, `INN`, `SNILS`, `OGRN`, `OGRNIP`, `KPP`, `PASSPORT_NUMBER`, `BANK_CARD_NUMBER`, `CVC`, `TOKEN`.

---

## Требования

- Docker Desktop с Compose V2
- Место на диске для образов Docker и моделей: основная Gemma занимает около 6,6 ГБ, служебная — около 0,8 ГБ, модель spaCy — около 638 МБ.
- RAM: минимум 8 ГБ, рекомендуется 16 ГБ

---

## Запуск

### 1. Настройка секретов

```bash
cp .env.example .env
```

Отредактировать `.env`:

```env
# Должен начинаться с "sk-"
# Сгенерировать: echo "sk-$(openssl rand -hex 32)"
LITELLM_MASTER_KEY=sk-...

UI_USERNAME=admin
UI_PASSWORD=...

# Сгенерировать: openssl rand -hex 16
POSTGRES_PASSWORD=...
```

### 2. Настройка политики фильтрации

Открыть `docker/litellm_config.yaml` и выставить нужные значения в `pii_entities_config` (`"MASK"` или `"BLOCK"`). По умолчанию всё в режиме `"MASK"`.

### 3. Запуск стека

Из папки `docker/`:

```bash
docker compose up --build -d
```

Из корня проекта:

```bash
docker compose -f docker/docker-compose.yml --env-file docker/.env up --build -d
```

При первом запуске загружаются модели. В Open WebUI основная модель называется `gemma4:e4b`; в Ollama используется сборка `gemma4:e4b-it-q4_K_M`.

### 4. Проверка готовности

```bash
# Детектор готов, когда появляется "HybridPIIDetector готов ✓"
docker logs -f pii_service

# Обе модели загружены, когда появляется ">>> модели готовы <<<"
docker logs -f pii_ollama_init
```

---

## Интерфейсы

| Сервис          | Адрес                           | Описание                                             |
|-----------------|---------------------------------|------------------------------------------------------|
| **Open WebUI**  | http://localhost:3000           | Основной чат-интерфейс                               |
| **LiteLLM UI**  | http://localhost:4000/ui        | Дашборд прокси — логи запросов, управление ключами   |
| **LiteLLM API** | http://localhost:4000           | OpenAI-совместимый REST API                          |
| **pii-service** | http://localhost:5001/docs      | Swagger UI — интерактивные `/analyze` и `/anonymize` |
| **Ollama**      | http://localhost:11434/api/tags | REST API Ollama — список установленных моделей       |

---

## Проверка работоспособности

### Состояние сервисов

```bash
docker ps --format "table {{.Names}}\t{{.Status}}"
```

Все сервисы кроме `pii_ollama_init` должны иметь статус `(healthy)`.

### Прямое обращение к pii-service

```bash
# Liveness
curl http://localhost:5001/health

# Детекция сущностей
curl -s -X POST http://localhost:5001/analyze \
  -H "Content-Type: application/json" \
  -d '{"text": "Меня зовут Иван Петров, ИНН 500100732259, тел. +7 916 123 45 67"}' \
  | python3 -m json.tool

# Анонимизация — возвращает text + items (формат Presidio)
curl -s -X POST http://localhost:5001/anonymize \
  -H "Content-Type: application/json" \
  -d '{"text": "Email: test@example.com, СНИЛС 112-233-445 95"}' \
  | python3 -m json.tool
```

### Сквозной тест через LiteLLM

```bash
KEY=<значение LITELLM_MASTER_KEY из .env>

# Список доступных моделей
curl -s -H "Authorization: Bearer $KEY" \
  http://localhost:4000/v1/models | python3 -m json.tool

# Режим MASK — LLM видит <NAME_1>, пользователь получает исходное имя (deanonymization)
curl -s -X POST http://localhost:4000/v1/chat/completions \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gemma4:e4b",
    "messages": [{"role": "user", "content": "Меня зовут Иван Петров, мой телефон +7 916 123 45 67"}]
  }' | python3 -m json.tool

# Режим BLOCK — ожидаемый ответ HTTP 400
curl -s -o /dev/null -w "%{http_code}\n" \
  -X POST http://localhost:4000/v1/chat/completions \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gemma4:e4b",
    "messages": [{"role": "user", "content": "Мой email: test@example.com"}]
  }'

# Активность guardrail в логах
docker logs pii_litellm | grep -i presidio
```

---

## Управление стендом

```bash
# Остановить без удаления данных
docker compose down

# Остановить и удалить все тома (модели Ollama, история чата, БД)
docker compose down -v

# Сменить политику фильтрации (без пересборки)
# 1. Изменить значения в docker/litellm_config.yaml
# 2. Перезапустить только litellm:
docker compose restart litellm

# После изменения версии и digest LiteLLM в docker-compose.yml
docker compose pull litellm && docker compose up -d litellm

# Пересобрать pii-service после изменений в pii_detector/
docker compose up --build -d pii-service

# Мониторинг ресурсов
docker stats pii_service pii_litellm pii_ollama pii_openwebui
```
