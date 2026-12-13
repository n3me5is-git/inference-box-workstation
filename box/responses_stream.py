import json
import uuid

from fastapi import HTTPException

from . import api_errors, media_mcp


def reasoning_item(text, identifier=None):
    return {"id": identifier or "rs_" + uuid.uuid4().hex, "type": "reasoning", "status": "completed",
            "summary": [{"type": "summary_text", "text": text}]}


def text_item(text, identifier=None):
    return {"id": identifier or "msg_" + uuid.uuid4().hex, "type": "message", "role": "assistant",
            "status": "completed", "content": [{"type": "output_text", "text": text, "annotations": []}]}


class ResponsesStream:
    def __init__(self):
        self.sequence = 0
        self.output = []
        self.text = {}
        self.tools = {}
        self.result = {"usage": {}}
        self.finish_reason = None

    def emit(self, kind, **fields):
        self.sequence += 1
        return media_mcp.sse({"type": kind, "sequence_number": self.sequence, **fields}, kind)

    def append_text(self, kind, delta):
        is_thought = kind == "reasoning"
        collection = "summary" if is_thought else "content"
        event = "reasoning_summary" if is_thought else "output_text"
        field = "summary_index" if is_thought else "content_index"
        if kind not in self.text:
            row = (reasoning_item if is_thought else text_item)("")
            position = len(self.output)
            self.output.append(row)
            self.text[kind] = (position, row, [])
            yield self.emit("response.output_item.added", output_index=position,
                            item={**row, "status": "in_progress", collection: []})
            prefix = "reasoning_summary_part" if is_thought else "content_part"
            yield self.emit(f"response.{prefix}.added", output_index=position,
                            item_id=row["id"], part=row[collection][0], **{field: 0})
        position, row, chunks = self.text[kind]
        chunks.append(delta)
        name = f"{event}_text" if is_thought else event
        yield self.emit(f"response.{name}.delta", output_index=position,
                        item_id=row["id"], delta=delta, **{field: 0},
                        **({} if is_thought else {"logprobs": []}))

    def feed(self, chunk):
        text = chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
        for line in text.splitlines():
            if line.startswith(":"):
                yield line + "\n\n"
            if not line.startswith("data: {"):
                continue
            event = json.loads(line[6:])
            if error := event.get("error"):
                code = str(error.get("code", ""))
                if code == api_errors.CONTEXT_CODE:
                    raise api_errors.ContextLengthError(prompt_tokens=error.get("prompt_tokens"),
                                                        context_length=error.get("context_length"))
                raise HTTPException(int(code) if code.isdigit() else 502, error.get("message", "Inference failed"))
            for name in ("usage", "citations", "web_search_query", "web_search_action", "web_search_status"):
                if event.get(name) is not None:
                    self.result[name] = event[name]
            for choice in event.get("choices") or ():
                self.finish_reason = choice.get("finish_reason") or self.finish_reason
                delta = choice.get("delta") or {}
                thought = delta.get("reasoning_content") or delta.get("reasoning")
                if thought:
                    yield from self.append_text("reasoning", thought)
                if content := delta.get("content"):
                    yield from self.append_text("message", content)
                for piece in delta.get("tool_calls") or ():
                    call = self.tools.setdefault(piece.get("index", 0), {"type": "function", "function": {}})
                    if piece.get("id"):
                        call["id"] = piece["id"]
                    for key, value in (piece.get("function") or {}).items():
                        if isinstance(value, str):
                            call["function"][key] = call["function"].get(key, "") + value

    def finish_text(self):
        assistant = {"role": "assistant", "content": None}
        for kind, (position, row, chunks) in self.text.items():
            thought = kind == "reasoning"
            collection = "summary" if thought else "content"
            field = "summary_index" if thought else "content_index"
            stream_type = "reasoning_summary_text" if thought else "output_text"
            part_type = "reasoning_summary_part" if thought else "content_part"
            text = "".join(chunks)
            row[collection][0]["text"] = text
            assistant["reasoning_content" if thought else "content"] = text
            common = {"output_index": position, "item_id": row["id"], field: 0}
            yield self.emit(f"response.{stream_type}.done", **common, text=text,
                            **({} if thought else {"logprobs": []}))
            yield self.emit(f"response.{part_type}.done", **common, part=row[collection][0])
            yield self.emit("response.output_item.done", output_index=position, item=row)
        if self.tools:
            assistant["tool_calls"] = [self.tools[index] for index in sorted(self.tools)]
        self.result["choices"] = [{"message": assistant, "finish_reason": self.finish_reason}]

    def emit_item(self, item):
        if item["type"] in {"reasoning", "message"}:
            collection = "summary" if item["type"] == "reasoning" else "content"
            yield from self.append_text(item["type"], item[collection][0]["text"])
            return
        index = len(self.output)
        self.output.append(item)
        active = {**item, "status": "in_progress"}
        if item["type"] == "function_call":
            active["arguments"] = ""
        yield self.emit("response.output_item.added", output_index=index, item=active)
        if item["type"] == "function_call":
            fields = {"output_index": index, "item_id": item["id"]}
            yield self.emit("response.function_call_arguments.delta", **fields, delta=item["arguments"])
            yield self.emit("response.function_call_arguments.done", **fields, arguments=item["arguments"])
        yield self.emit("response.output_item.done", output_index=index, item=item)
