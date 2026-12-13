import ipaddress
import socket

import psutil


LAN = tuple(map(ipaddress.IPv4Network, ("192.168.0.0/16", "10.0.0.0/8", "172.16.0.0/12")))
TAILSCALE = ipaddress.IPv4Network("100.64.0.0/10")


def local_addresses():
    interfaces = psutil.net_if_addrs()
    status = psutil.net_if_stats()
    addresses = set()
    for name, entries in interfaces.items():
        if name in status and not status[name].isup:
            continue
        addresses.update(ipaddress.IPv4Address(item.address) for item in entries if item.family == socket.AF_INET)
    return addresses


def default_route_address():
    # A UDP connect selects the interface without sending a packet.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
            route.connect(("192.0.2.1", 9))
            return ipaddress.IPv4Address(route.getsockname()[0])
    except OSError:
        return None


def listener_urls(host, port, addresses, primary_lan, *, tailscale=False):
    rows = []
    if host == "0.0.0.0":
        lan = sorted(address for address in addresses if any(address in net for net in LAN))
        if primary_lan in lan:
            lan.remove(primary_lan)
            lan.insert(0, primary_lan)
        rows.extend({"label": f"{'IP LAN' if index == 0 else 'Altra interfaccia LAN'} · {address}",
                     "url": f"http://{address}:{port}"}
                    for index, address in enumerate(lan))
        name = socket.gethostname().lower()
        rows.append({"label": f"Hostname · {name}", "url": f"http://{name}:{port}"})
        if tailscale:
            rows.extend({"label": f"IP Tailscale · {address}", "url": f"http://{address}:{port}"}
                        for address in sorted(addresses) if address in TAILSCALE)
    rows.append({"label": "Solo su questo PC", "url": f"http://127.0.0.1:{port}"})
    return rows


def listener_addresses(settings):
    addresses = local_addresses() if "0.0.0.0" in (settings.api_host, settings.admin_host) else set()
    primary_lan = default_route_address() if addresses else None
    return {"api": listener_urls(settings.api_host, settings.api_port, addresses, primary_lan, tailscale=True),
            "settings": listener_urls(settings.admin_host, settings.admin_port, addresses, primary_lan)}
