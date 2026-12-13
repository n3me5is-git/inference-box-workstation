import asyncio
import json
import time
import uuid
from collections import OrderedDict
from contextlib import aclosing

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from . import api_errors, progress, responses_stream

TTL = 900
STATE_LIMIT = 12 * 2**20
ENTRY_LIMIT = 64


class History:
    def __init__(self):
        self.items = OrderedDict()
        self.bytes = 0

    def forget(self, identifier):
        self.bytes -= len(self.items.pop(identifier)[2])

    def purge(self):
        now = time.monotonic()
        while self.items and next(iter(self.items.values()))[1] <= now:
            self.forget(next(iter(self.items)))

    def get(self, identifier, owner):
        self.purge()
        value = self.items.get(identifier)
        if not value or value[0] != owner:
            raise HTTPException(404, "Previous response unavailable. Send the conversation in input.")
        return json.loads(value[2])

    def put(self, identifier, owner, state):
        self.purge()
        data = json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode()
        if len(data) > STATE_LIMIT:
            raise HTTPException(413, "Response history is too large to retain. Resend the history as input.")
        while self.items and (len(self.items) >= ENTRY_LIMIT or self.bytes + len(data) > STATE_LIMIT):
            self.forget(next(iter(self.items)))
        self.items[identifier] = (owner, time.monotonic() + TTL, data)
        self.bytes += len(data)

    def revoke(self, owner):
        for identifier, (key, _, _) in tuple(self.items.items()):
            if owner == key:
                self.forget(identifier)

    async def watch(self):
        while True:
            await asyncio.sleep(5)
            self.purge()


def messages_from(value):
    if isinstance(value, str):
        return [{"role": "user", "content": value}]
    if not isinstance(value, list):
        raise HTTPException(400, "Responses needs text or input items")
    messages = []
    for item in value:
        if not isinstance(item, dict):
            raise HTTPException(400, "Invalid input message")
        kind = item.get("type")
        if kind == "function_call":
            call_id = item.get("call_id")
            if not all(isinstance(v, str) and v for v in (call_id, item.get("name"))) or not isinstance(item.get("arguments"), str):
                raise HTTPException(400, "Invalid function_call history item")
            call = {"id": call_id, "type": "function",
                    "function": {"name": item["name"], "arguments": item["arguments"]}}
            if messages and messages[-1].get("role") == "assistant":
                messages[-1].setdefault("tool_calls", []).append(call)
            else:
                messages.append({"role": "assistant", "content": None, "tool_calls": [call]})
        elif kind == "function_call_output":
            if not isinstance(item.get("call_id"), str) or "output" not in item:
                raise HTTPException(400, "Invalid function_call_output")
            output = item["output"]
            messages.append({"role": "tool", "tool_call_id": item["call_id"],
                             "content": output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)})
        elif kind not in ("reasoning", "web_search_call"):
            role = item.get("role")
            if role not in ("system", "developer", "user", "assistant", "tool"):
                raise HTTPException(400, "Unknown Responses input item")
            message = {"role": "system" if role == "developer" else role, "content": item.get("content")}
            if isinstance(message["content"], list):
                parts = []
                for part in message["content"]:
                    if not isinstance(part, dict):
                        raise HTTPException(400, "Invalid input message element")
                    if part.get("type") in ("input_text", "output_text"):
                        part = {"type": "text", "text": part.get("text")}
                    elif part.get("type") == "input_image":
                        part = {"type": "image_url", "image_url": {"url": part.get("image_url")}}
                    parts.append(part)
                message["content"] = parts
            for key in ("tool_calls", "tool_call_id"):
                if key in item:
                    message[key] = item[key]
            if role == "assistant" and messages and messages[-1].get("tool_calls") and not messages[-1].get("content"):
                messages[-1]["content"] = message["content"]
            else:
                messages.append(message)
    return messages


def chat_tools(raw):
    if not isinstance(raw, list):
        raise HTTPException(400, "tools must be an array")
    tools = []
    for item in raw:
        if not isinstance(item, dict):
            raise HTTPException(400, "Invalid tool description")
        if item.get("type") == "function":
            function = item.get("function")
            if not isinstance(function, dict):
                function = {key: item[key] for key in ("name", "description", "parameters", "strict") if key in item}
            if not isinstance(function.get("name"), str) or not function["name"]:
                raise HTTPException(400, "A function tool needs a name")
            tools.append({"type": "function", "function": function})
        elif item.get("type") in ("web_search", "web_search_preview"):
            tools.append(item)
        else:
            raise HTTPException(400, "Use function tools or web_search. Connect to MCP from the agent.")
    return tools


def response_output(result):
    assistant = result["choices"][0]["message"]
    text = assistant.get("content") or ""
    calls = assistant.get("tool_calls") or []
    sources = result.get("citations", [])
    output = []
    action = result.get("web_search_action")
    if action or sources or result.get("web_search_query"):
        action = action or {"type": "search",
                            **({"query": result["web_search_query"]} if "web_search_query" in result else {}),
                            "sources": [{"type": "url", "url": url} for url in sources]}
        output.append({"id": "ws_" + uuid.uuid4().hex, "type": "web_search_call",
                       "status": result.get("web_search_status", "completed"), "action": action})
    if thinking := assistant.get("reasoning_content") or assistant.get("reasoning"):
        output.append(responses_stream.reasoning_item(thinking))
    if text or not calls:
        output.append(responses_stream.text_item(text))
    for call in calls:
        output.append({"id": "fc_" + uuid.uuid4().hex, "type": "function_call", "status": "completed",
                       "call_id": call["id"], "name": call["function"]["name"],
                       "arguments": call["function"].get("arguments") or "{}"})
    return output, assistant


async def request(api, principal, body, chat_route, endpoint):
    store = body.get("store", False)
    stream = body.get("stream", False)
    if type(store) is not bool or type(stream) is not bool:
        raise HTTPException(400, "store and stream must be booleans")
    if api.strict and api.runtime.tunnel.mode == "quick" and stream:
        raise HTTPException(400, "Cloudflare Quick Tunnel does not carry SSE")
    previous = body.get("previous_response_id")
    history = api.runtime.responses
    saved = {}
    if previous is not None:
        if not isinstance(previous, str) or not previous.startswith("resp_"):
            raise HTTPException(400, "Invalid previous_response_id")
        saved = history.get(previous, principal.id)
    messages = [*saved.get("messages", []), *messages_from(body.get("input", [] if saved else None))]
    if not messages:
        raise HTTPException(400, "Provide input")
    raw_tools = body.get("tools", saved.get("tools", []))
    data = {"model": body.get("model", saved.get("model")), "messages": messages, "tools": chat_tools(raw_tools)}
    if isinstance(body.get("instructions"), str):
        data["messages"] = [{"role": "system", "content": body["instructions"]}, *messages]
    for key in ("context_length", "device", "wait_for_jobs", "temperature", "top_p", "parallel_tool_calls",
                "tool_choice", "loop_passes", "web_search_options", "reasoning_budget_tokens"):
        if key in body:
            data[key] = body[key]
        elif key in ("context_length", "device") and key in saved:
            data[key] = saved[key]
    choice = data.get("tool_choice")
    if isinstance(choice, dict) and choice.get("type") == "function" and isinstance(choice.get("name"), str):
        data["tool_choice"] = {"type": "function", "function": {"name": choice["name"]}}
    reasoning = body.get("reasoning")
    if isinstance(reasoning, dict) and "effort" in reasoning:
        data["reasoning_effort"] = reasoning["effort"]
    if "max_output_tokens" in body:
        data["max_tokens"] = body["max_output_tokens"]

    api.model(data, principal, endpoint, ("llm", "ocr"))
    api.dependencies(data, principal)
    snapshot = {"id": "resp_" + uuid.uuid4().hex, "object": "response", "created_at": int(time.time()),
                "model": api.model_selector(data, ("llm", "ocr")), "status": "in_progress", "output": [],
                "store": store, "previous_response_id": previous}

    def finish(result, output, assistant):
        if store:
            history.put(snapshot["id"], principal.id, {
                "model": snapshot["model"], "tools": raw_tools, "messages": [*messages, assistant],
                **{key: data[key] for key in ("context_length", "device") if key in data},
            })
        stats = result.get("usage", {})
        usage = {"input_tokens": stats.get("prompt_tokens", 0), "output_tokens": stats.get("completion_tokens", 0),
                 "total_tokens": stats.get("total_tokens", 0)}
        cached = (stats.get("prompt_tokens_details") or {}).get("cached_tokens")
        if type(cached) is int:
            usage["input_tokens_details"] = {"cached_tokens": cached}
        status = "incomplete" if result["choices"][0].get("finish_reason") == "length" else "completed"
        return {**snapshot, "status": status, "output": output,
                "incomplete_details": {"reason": "max_output_tokens"} if status == "incomplete" else None,
                "usage": usage}

    if not stream:
        upstream = await api.chat(chat_route, data, principal, endpoint)
        result = json.loads(upstream.body)
        return finish(result, *response_output(result))

    async def events():
        event_stream = responses_stream.ResponsesStream()
        emit = event_stream.emit
        try:
            yield emit("response.created", response=snapshot)
            upstream = await api.chat(chat_route, {**data, "reasoning_format": "deepseek", "stream": True,
                                      "stream_options": {"include_usage": True}}, principal, endpoint)
            if isinstance(upstream, StreamingResponse):
                async with aclosing(upstream.body_iterator) as chunks:
                    async for chunk in chunks:
                        for event in event_stream.feed(chunk):
                            yield event
                if event_stream.finish_reason is None:
                    raise HTTPException(502, "Model stream ended before a final event")
                for event in event_stream.finish_text():
                    yield event
                payload = event_stream.result
                items, assistant = response_output(payload)
                items = [item for item in items if item["type"] not in event_stream.text]
                for item in items:
                    if item["type"] == "message":
                        continue
                    for event in event_stream.emit_item(item):
                        yield event
            else:
                payload = json.loads(upstream.body)
                items, assistant = response_output(payload)
                for item in items:
                    for event in event_stream.emit_item(item):
                        yield event
                for event in event_stream.finish_text():
                    yield event
            result = finish(payload, event_stream.output, assistant)
            yield emit("response." + result["status"], response=result)
        except HTTPException as error:
            if (trace := progress.current.get()) is not None:
                trace.finish(error.status_code)
            failed = {**snapshot, "status": "failed", "error": api_errors.error_data(error, responses=True)}
            yield emit("response.failed", response=failed)

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
