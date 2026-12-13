import json
import re
from urllib.parse import urlsplit


HOSTNAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+", re.ASCII)


def public_hosts(config, port):
    rules = config.get("ingress") if isinstance(config, dict) else None
    if not isinstance(rules, list):
        return []
    urls = []
    for rule in rules:
        if not isinstance(rule, dict) or rule.get("path"):
            continue
        try:
            service = urlsplit(rule.get("service", ""))
            matches = (service.scheme == "http" and service.hostname in {"127.0.0.1", "localhost"}
                       and service.port == port and service.path in {"", "/"} and not service.query
                       and not service.fragment and service.username is None)
        except (ValueError, TypeError, AttributeError):
            continue
        host = rule.get("hostname")
        if matches and isinstance(host, str) and HOSTNAME.fullmatch(host.lower()) and len(host) <= 253:
            url = "https://" + host.lower()
            if url not in urls:
                urls.append(url)
    return urls


QUICK_HOST = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com(?=[\s\"|]|$)")
CONFIG_UPDATE = "Updated to new configuration"


def reported_urls(line, mode, port):
    if mode == "quick":
        match = QUICK_HOST.search(line)
        return [match[0]] if match else None
    if CONFIG_UPDATE not in line:
        return None
    try:
        if line.lstrip().startswith("{"):
            config = json.loads(line).get("config")
        elif " config=" in line:
            config = json.JSONDecoder().raw_decode(line.split(" config=", 1)[1])[0]
        else:
            return None
        if isinstance(config, str):
            config = json.loads(config)
        return public_hosts(config, port)
    except (ValueError, AttributeError):
        return None
