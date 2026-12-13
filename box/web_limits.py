import json

from fastapi import HTTPException


MIN_RESULT_BYTES = 256
MAX_RESULT_BYTES = 65536


def dumps(value):
    return json.dumps(value, ensure_ascii=False)


def size(value):
    return len(dumps(value).encode("utf-8"))


def request_budget(options, ceiling):
    requested = options.get("max_result_bytes", ceiling)
    if type(requested) is not int or not MIN_RESULT_BYTES <= requested <= MAX_RESULT_BYTES:
        raise HTTPException(400, f"max_result_bytes must be an integer from {MIN_RESULT_BYTES} to {MAX_RESULT_BYTES}")
    return min(requested, ceiling)


def context_budget(data, context, ceiling, usage=None):
    if not context:
        return ceiling
    usage = usage or {}
    prompt = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens", 0)
    completion = completion if type(completion) is int and completion >= 0 else 0
    if type(prompt) is int and prompt > 0:
        used = prompt + completion
    else:
        used = size({key: data[key] for key in ("messages", "tools") if key in data})
    output = next((data[key] for key in ("max_completion_tokens", "max_tokens")
                   if type(data.get(key)) is int and data[key] > 0), min(2048, context // 4))
    # Leave space for the next answer and the tool/message template around the result.
    return max(0, min(ceiling, context - used - max(0, output - completion) - 512))


def text_prefix(text, budget):
    if size(text) <= budget:
        return text
    lower, upper = 0, min(len(text), max(0, budget))
    while lower < upper:
        middle = (lower + upper + 1) // 2
        if size(text[:middle]) <= budget:
            lower = middle
        else:
            upper = middle - 1
    return text[:lower]


def search_results(rows, budget):
    results = []
    for index, row in enumerate(rows):
        remaining = budget - size(results) - (2 if results else 0)
        candidate = {key: row.get(key, "") for key in ("url", "provider")}
        fields = ["title", "snippet"] + (["excerpt"] if "excerpt" in row else [])
        candidate.update(dict.fromkeys(fields, ""))
        minimum = size(candidate)
        if minimum > remaining:
            continue
        share = max(minimum, remaining // (len(rows) - index))
        for field in fields:
            free = share - size(candidate)
            if field == "title":
                free = min(free, 192)
            elif field == "snippet" and "excerpt" in row:
                free //= 3
            candidate[field] = text_prefix(row.get(field) or "", free + 2)
        results.append(candidate)
    return results


def page_result(page, budget, start_index):
    if size(page) <= budget:
        return page
    text = page["text"]
    clipped = {**page, "text": "", "next_start_index": start_index + len(text)}
    if size(clipped) >= budget:
        raise HTTPException(400, "max_result_bytes is too small for this page's metadata")
    clipped["text"] = text_prefix(text, budget - size(clipped) + 2)
    if not clipped["text"] and text:
        raise HTTPException(400, "max_result_bytes leaves no room for page text")
    clipped["next_start_index"] = start_index + len(clipped["text"])
    return clipped
