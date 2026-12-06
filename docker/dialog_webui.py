"""ASGI entry for the pinned Open WebUI. Keep task history structured until the guardrail."""
import os

import aiohttp
from starlette.background import BackgroundTask
from starlette.responses import StreamingResponse

from fastapi import HTTPException
from open_webui.env import BYPASS_MODEL_ACCESS_CONTROL
from open_webui.main import app
from open_webui.routers import tasks
from open_webui.routers.pipelines import get_sorted_filters
from open_webui.utils.models import check_model_access
from open_webui.utils.misc import get_content_from_message
from open_webui.utils.task import prompt_template

from dialog_tasks import encode_task


async def _template(template, messages, user):
    # Expand date and profile variables here; the guard applies history windows.
    return await prompt_template(template, user)


async def _autocomplete_template(template, prompt, messages, type, user):
    return await prompt_template(template.replace("{{TYPE}}", type or ""), user)


def _moa_template(template, prompt, responses):
    return template


_inlet = tasks.process_pipeline_inlet_filter
_generate = tasks.generate_chat_completion
_TASKS = {"title_generation", "tags_generation", "follow_up_generation", "query_generation", "image_prompt_generation",
          "autocomplete_generation", "emoji_generation", "moa_response_generation"}


async def _task_inlet(request, payload, user, models):
    if (payload.get("metadata") or {}).get("task") in _TASKS:
        model_id = payload["model"]
        model = models[model_id]
        if user.role == "user" and not BYPASS_MODEL_ACCESS_CONTROL:
            await check_model_access(user, model)
        # A configured WebUI pipeline is an additional policy boundary. Sending
        # the task directly would silently bypass it; its protocol needs an adapter.
        if "pipeline" in model or get_sorted_filters(model_id, models):
            raise HTTPException(503, "Structured PII tasks require integration with the configured WebUI pipeline")
        return payload
    return await _inlet(request, payload, user, models)


async def _generate_task(request, form_data, user):
    meta = form_data.get("metadata") or {}
    if meta.get("task") not in _TASKS:
        return await _generate(request, form_data=form_data, user=user)
    body = meta["task_body"]
    messages = []
    task = meta["task"]
    history = () if task in ("emoji_generation", "moa_response_generation") else body.get("messages") or ()
    for message in history:
        text = get_content_from_message(message)
        if text is not None:
            messages.append({"role": message["role"], "content": text})
    secret = os.environ["PII_TASK_KEY"]
    owner, chat = str(user.id), body.get("chat_id")
    prompt = body["prompt"] if task in ("autocomplete_generation", "emoji_generation", "moa_response_generation") else None
    responses = body["responses"] if task == "moa_response_generation" else ()
    wire = encode_task(secret, owner, chat, body["model"], messages, form_data["messages"][0]["content"],
                       prompt, responses)
    payload = {key: form_data[key] for key in ("model", "stream", "max_tokens", "max_completion_tokens")
               if key in form_data}
    payload.update(messages=[{"role": "user", "content": wire}], guardrails=["pii-filter"])
    headers = {"Authorization": "Bearer " + secret, "X-OpenWebUI-User-Id": owner, "X-OpenWebUI-Task-Protocol": "1"}
    if chat:
        headers["X-OpenWebUI-Chat-Id"] = chat
    # The unrendered branch can only be sent to the internal guardrail proxy.
    # This URL is independent of model/provider endpoints configured in WebUI.
    url = os.environ["PII_TASK_GATEWAY"].rstrip("/") + "/chat/completions"
    session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90))
    try:
        response = await session.post(url, json=payload, headers=headers, allow_redirects=False)
        if response.status != 200:
            raise RuntimeError(f"PII task gateway returned HTTP {response.status}")
        if payload["stream"]:
            return StreamingResponse(response.content.iter_any(), media_type="text/event-stream",
                                     background=BackgroundTask(session.close))
        result = await response.json()
    except BaseException:
        await session.close()
        raise
    await session.close()
    return result


tasks.title_generation_template = tasks.tags_generation_template = tasks.follow_up_generation_template = _template
tasks.query_generation_template = tasks.image_prompt_generation_template = _template
tasks.emoji_generation_template = _template
tasks.autocomplete_generation_template = _autocomplete_template
tasks.moa_response_generation_template = _moa_template
tasks.process_pipeline_inlet_filter = _task_inlet
tasks.generate_chat_completion = _generate_task
