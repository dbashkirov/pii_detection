"""Isolated task router for the end-to-end gateway contract. Use a disposable container."""
from types import SimpleNamespace
import asyncio
import sys
from unittest.mock import AsyncMock, patch
import uvicorn
from fastapi import FastAPI

sys.path.insert(0, "/app/backend")
from dialog_webui import tasks

app = FastAPI()
app.include_router(tasks.router)
app.dependency_overrides[tasks.get_verified_user] = lambda: SimpleNamespace(id="user-a", email="test@example.org", role="admin", name="Test")
app.state.config = SimpleNamespace(
    ENABLE_AUTOCOMPLETE_GENERATION=True, AUTOCOMPLETE_GENERATION_INPUT_MAX_LENGTH=0,
    AUTOCOMPLETE_GENERATION_PROMPT_TEMPLATE="{{MESSAGES:END:1}} | {{prompt}}",
    TASK_MODEL="", TASK_MODEL_EXTERNAL="demo-task",
    ENABLE_TITLE_GENERATION=True, ENABLE_TAGS_GENERATION=True, ENABLE_FOLLOW_UP_GENERATION=True,
    ENABLE_SEARCH_QUERY_GENERATION=True, ENABLE_RETRIEVAL_QUERY_GENERATION=True,
    TITLE_GENERATION_PROMPT_TEMPLATE="", TAGS_GENERATION_PROMPT_TEMPLATE="", FOLLOW_UP_GENERATION_PROMPT_TEMPLATE="",
    QUERY_GENERATION_PROMPT_TEMPLATE="", IMAGE_PROMPT_GENERATION_PROMPT_TEMPLATE="",
)
app.state.MODELS = {model: {"id": model, "owned_by": "openai"} for model in ("demo", "demo-task")}

async def check_policy():
    from dialog_webui import _task_inlet
    from fastapi import HTTPException
    payload = {"model": "demo", "metadata": {"task": "title_generation"}}
    user = SimpleNamespace(role="user")
    deny = AsyncMock(side_effect=PermissionError("fixture model is restricted"))
    with patch("dialog_webui.BYPASS_MODEL_ACCESS_CONTROL", False), patch("dialog_webui.check_model_access", deny):
        try:
            await _task_inlet(None, payload, user, app.state.MODELS)
        except PermissionError:
            pass
        else:
            raise AssertionError("Denied task reached the generation path")
        deny.assert_awaited_once()
    models = {**app.state.MODELS, "policy": {"pipeline": {"type":"filter", "pipelines":["*"], "priority":0}}}
    try:
        await _task_inlet(None, payload, SimpleNamespace(role="admin"), models)
    except HTTPException as error:
        assert error.status_code == 503
    else:
        raise AssertionError("Configured pipeline was bypassed")


if __name__ == "__main__":
    asyncio.run(check_policy())
    uvicorn.run(app, host="0.0.0.0", port=8080)
