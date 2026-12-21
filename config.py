from dataclasses import dataclass  # Структура для типизированных настроек приложения
import os  # Чтение переменных окружения
from pathlib import Path  # Работа с путями файловой системы
from typing import Any  # Типизация словаря OpenAPI

from dotenv import load_dotenv  # Загрузка переменных из .env

load_dotenv()

DEFAULT_PUBLIC_API_URL = (os.getenv("PUBLIC_API_URL") or "https://status.cryteam.ru").strip().rstrip("/")


@dataclass(frozen=True)
class Settings:
    """Основные настройки бота, БД и HTTP API."""

    bot_token: str
    api_secret_key: str
    api_host: str
    api_port: int
    public_api_url: str
    db_path: Path
    admin_ids: frozenset[int]


def load_settings() -> Settings:
    """Читает и валидирует настройки из окружения."""
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    api_secret_key = os.getenv("API_SECRET_KEY", "").strip()
    api_host = os.getenv("API_HOST", "0.0.0.0").strip()
    # В Pterodactyl порт выделения приходит в SERVER_PORT
    api_port = int(os.getenv("API_PORT") or os.getenv("SERVER_PORT") or "8080")
    public_api_url = (os.getenv("PUBLIC_API_URL") or DEFAULT_PUBLIC_API_URL).strip().rstrip("/")
    db_path = Path(os.getenv("DB_PATH", "services_status.db"))

    admin_ids = frozenset(
        int(item.strip())
        for item in os.getenv("ADMIN_IDS", "").split(",")
        if item.strip().isdigit()
    )

    if not bot_token:
        raise RuntimeError("Не задан BOT_TOKEN в .env")
    if not api_secret_key:
        raise RuntimeError("Не задан API_SECRET_KEY в .env")

    return Settings(
        bot_token=bot_token,
        api_secret_key=api_secret_key,
        api_host=api_host,
        api_port=api_port,
        public_api_url=public_api_url,
        db_path=db_path,
        admin_ids=admin_ids,
    )


OPENAPI_SPEC: dict[str, Any] = {
    "openapi": "3.0.3",
    "info": {
        "title": "Service Status & Client Notification API",
        "version": "1.2.0",
        "description": (
            "REST API для управления услугами (боты, сайты, серверы, API), "
            "обновления статусов, рассылки клиентам в Telegram и управления привязками.\n\n"
            "**Авторизация:**\n"
            "- Мастер-ключ (`API_SECRET_KEY` из `.env`) в заголовке `X-API-Key` — полный доступ ко всем методам.\n"
            "- Персональный ключ услуги (`svc_...`) в заголовке `X-API-Key` или поле `api_key` тела запроса — "
            "доступ к `POST /api/notify` и `GET /api/services/{service_id}` для конкретной услуги."
        ),
    },
    "servers": [
        {"url": DEFAULT_PUBLIC_API_URL, "description": "Основной сервер API"},
    ],
    "tags": [
        {"name": "System", "description": "Проверка состояния сервиса и документация"},
        {"name": "Services", "description": "Управление услугами и публикация статусов"},
        {"name": "Clients", "description": "Привязка и отвязка клиентов по chat_id или @username"},
    ],
    "components": {
        "securitySchemes": {
            "ApiKeyAuth": {
                "type": "apiKey",
                "in": "header",
                "name": "X-API-Key",
                "description": "Мастер-ключ (API_SECRET_KEY) или персональный ключ услуги (svc_...)",
            }
        },
        "schemas": {
            "ErrorResponse": {
                "type": "object",
                "properties": {
                    "ok": {"type": "boolean", "example": False},
                    "error": {"type": "string", "example": "unauthorized"},
                    "detail": {"type": "string", "example": "Неверный или отсутствующий X-API-Key"},
                },
            },
            "ServicePublic": {
                "type": "object",
                "description": "Данные услуги для внешнего клиента/мониторинга (без секретного api_key)",
                "properties": {
                    "service_id": {"type": "string", "example": "site_a1b2c3"},
                    "name": {"type": "string", "example": "Основной сайт клиента"},
                    "status": {"type": "string", "example": "online"},
                    "message": {"type": "string", "example": "Все узлы работают в штатном режиме"},
                    "updated_at": {"type": "string", "format": "date-time", "example": "2026-12-16T10:30:00+00:00"},
                },
            },
            "ServiceAdmin": {
                "type": "object",
                "description": "Полная карточка услуги (включая сгенерированный api_key)",
                "allOf": [{"$ref": "#/components/schemas/ServicePublic"}],
                "properties": {
                    "api_key": {"type": "string", "example": "svc_example_generated_token_123"},
                },
            },
            "CreateServiceRequest": {
                "type": "object",
                "required": ["service_id", "name"],
                "properties": {
                    "service_id": {"type": "string", "example": "bot_orders_01"},
                    "name": {"type": "string", "example": "Бот приёма заказов"},
                    "status": {"type": "string", "default": "online", "example": "online"},
                    "message": {"type": "string", "default": "Услуга подключена", "example": "Сервис запущен"},
                },
            },
            "NotifyRequest": {
                "type": "object",
                "required": ["status"],
                "properties": {
                    "service_id": {
                        "type": "string",
                        "description": "Обязателен при запросе с мастер-ключом; при запросе с ключом услуги берётся из ключа",
                        "example": "site_a1b2c3",
                    },
                    "name": {"type": "string", "example": "Основной сайт клиента"},
                    "status": {"type": "string", "example": "degraded"},
                    "message": {"type": "string", "example": "Кратковременная просадка ответа API на 1.5 сек"},
                    "chat_ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "Необязательно. Если не задано, рассылается всем привязанным клиентам услуги",
                        "example": [123456789],
                    },
                    "notify": {
                        "type": "boolean",
                        "default": True,
                        "description": "Отправлять ли уведомление в Telegram при обновлении статуса",
                    },
                },
            },
            "ClientBindingRequest": {
                "type": "object",
                "required": ["service_id", "client"],
                "properties": {
                    "service_id": {"type": "string", "example": "site_a1b2c3"},
                    "client": {
                        "type": "string",
                        "description": "Telegram chat_id (число) или @username клиента, который уже запускал бота",
                        "example": "@ivan_client",
                    },
                },
            },
        },
    },
    "paths": {
        "/openapi.json": {
            "get": {
                "tags": ["System"],
                "summary": "Получить спецификацию OpenAPI 3.0.3 (JSON)",
                "responses": {
                    "200": {"description": "Схема OpenAPI в формате JSON"},
                },
            }
        },
        "/docs": {
            "get": {
                "tags": ["System"],
                "summary": "Интерактивная документация Swagger UI",
                "responses": {
                    "200": {"description": "HTML-страница Swagger UI"},
                },
            }
        },
        "/api/health": {
            "get": {
                "tags": ["System"],
                "summary": "Проверка доступности API и подключения к SQLite",
                "responses": {
                    "200": {
                        "description": "Сервис работает корректно",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "ok": {"type": "boolean", "example": True},
                                        "storage": {"type": "string", "example": "sqlite"},
                                    },
                                }
                            }
                        },
                    }
                },
            }
        },
        "/api/services": {
            "get": {
                "tags": ["Services"],
                "summary": "Список всех услуг в общей базе",
                "description": "Возвращает список услуг. При запросе с мастер-ключом возвращает ключи услуг (`include_keys=true` опционально), при запросе с ключом услуги — только эту услугу.",
                "security": [{"ApiKeyAuth": []}],
                "parameters": [
                    {
                        "name": "include_keys",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "boolean", "default": False},
                        "description": "Включать ли api_key в ответ (только для мастер-ключа)",
                    }
                ],
                "responses": {
                    "200": {"description": "Список услуг"},
                    "401": {"$ref": "#/components/schemas/ErrorResponse"},
                },
            },
            "post": {
                "tags": ["Services"],
                "summary": "Создать новую услугу с автогенерацией API-ключа",
                "description": "Доступно только по мастер-ключу (`API_SECRET_KEY`). Генерирует уникальный ключ вида `svc_...`.",
                "security": [{"ApiKeyAuth": []}],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/CreateServiceRequest"}
                        }
                    },
                },
                "responses": {
                    "201": {
                        "description": "Услуга создана, возвращается карточка с api_key",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "ok": {"type": "boolean", "example": True},
                                        "service": {"$ref": "#/components/schemas/ServiceAdmin"},
                                    },
                                }
                            }
                        },
                    },
                    "400": {"$ref": "#/components/schemas/ErrorResponse"},
                    "401": {"$ref": "#/components/schemas/ErrorResponse"},
                    "409": {"$ref": "#/components/schemas/ErrorResponse"},
                },
            },
        },
        "/api/services/{service_id}": {
            "get": {
                "tags": ["Services"],
                "summary": "Получить статус конкретной услуги и список привязанных chat_id",
                "security": [{"ApiKeyAuth": []}],
                "parameters": [
                    {
                        "name": "service_id",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string"},
                        "example": "site_a1b2c3",
                    }
                ],
                "responses": {
                    "200": {"description": "Данные услуги и привязанные chat_id"},
                    "401": {"$ref": "#/components/schemas/ErrorResponse"},
                    "404": {"$ref": "#/components/schemas/ErrorResponse"},
                },
            },
            "delete": {
                "tags": ["Services"],
                "summary": "Удалить услугу и её привязки к клиентам",
                "description": "Доступно только по мастер-ключу (`API_SECRET_KEY`).",
                "security": [{"ApiKeyAuth": []}],
                "parameters": [
                    {
                        "name": "service_id",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string"},
                        "example": "site_a1b2c3",
                    }
                ],
                "responses": {
                    "200": {"description": "Услуга удалена"},
                    "401": {"$ref": "#/components/schemas/ErrorResponse"},
                    "404": {"$ref": "#/components/schemas/ErrorResponse"},
                },
            },
        },
        "/api/services/{service_id}/rotate-key": {
            "post": {
                "tags": ["Services"],
                "summary": "Перевыпустить API-ключ для услуги",
                "description": "Доступно только по мастер-ключу (`API_SECRET_KEY`). Старый ключ услуги перестаёт действовать.",
                "security": [{"ApiKeyAuth": []}],
                "parameters": [
                    {
                        "name": "service_id",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string"},
                        "example": "site_a1b2c3",
                    }
                ],
                "responses": {
                    "200": {"description": "Новый API-ключ сгенерирован"},
                    "401": {"$ref": "#/components/schemas/ErrorResponse"},
                    "404": {"$ref": "#/components/schemas/ErrorResponse"},
                },
            }
        },
        "/api/notify": {
            "post": {
                "tags": ["Services"],
                "summary": "Обновить статус услуги и отправить уведомления в Telegram",
                "description": "Принимает мастер-ключ или персональный ключ услуги (`svc_...`). Обновляет статус в SQLite и рассылает сообщение привязанным клиентам (или указанным `chat_ids`).",
                "security": [{"ApiKeyAuth": []}],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/NotifyRequest"}
                        }
                    },
                },
                "responses": {
                    "200": {"description": "Статус обновлён, статистика рассылки возвращена"},
                    "400": {"$ref": "#/components/schemas/ErrorResponse"},
                    "401": {"$ref": "#/components/schemas/ErrorResponse"},
                    "404": {"$ref": "#/components/schemas/ErrorResponse"},
                },
            }
        },
        "/api/clients/bind": {
            "post": {
                "tags": ["Clients"],
                "summary": "Привязать клиента к услуге по chat_id или @username",
                "description": "Доступно только по мастер-ключу (`API_SECRET_KEY`).",
                "security": [{"ApiKeyAuth": []}],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/ClientBindingRequest"}
                        }
                    },
                },
                "responses": {
                    "200": {"description": "Клиент привязан к услуге"},
                    "400": {"$ref": "#/components/schemas/ErrorResponse"},
                    "401": {"$ref": "#/components/schemas/ErrorResponse"},
                    "404": {"$ref": "#/components/schemas/ErrorResponse"},
                },
            }
        },
        "/api/clients/unbind": {
            "post": {
                "tags": ["Clients"],
                "summary": "Отвязать клиента от услуги по chat_id или @username",
                "description": "Доступно только по мастер-ключу (`API_SECRET_KEY`).",
                "security": [{"ApiKeyAuth": []}],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/ClientBindingRequest"}
                        }
                    },
                },
                "responses": {
                    "200": {"description": "Привязка снята"},
                    "400": {"$ref": "#/components/schemas/ErrorResponse"},
                    "401": {"$ref": "#/components/schemas/ErrorResponse"},
                    "404": {"$ref": "#/components/schemas/ErrorResponse"},
                },
            }
        },
    },
}