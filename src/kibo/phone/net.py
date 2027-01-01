"""哪些算家里的地址，这台电脑现在有哪几个。有好几个的要排先后，慢的时候八九秒，只在后台线程里叫。"""
from __future__ import annotations

from ipaddress import IPv4Address, IPv4Network
import logging
import socket

logger = logging.getLogger(__name__)
HOME = tuple(map(IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def is_home(ip) -> bool:
    try:
        address = IPv4Address(ip)
    except ValueError:
        return False
    return any(address in network for network in HOME)


def _mine() -> list:
    return socket.gethostbyname_ex(socket.gethostname())[2]


def homes() -> frozenset | None:
    """现在有哪几个家里的地址，不排先后，马上就有。问不出来是 None。"""
    try:
        return frozenset(filter(is_home, _mine()))
    except OSError:
        return None


def _ranked() -> list:
    from apmap.bsm.lan import lan_addresses             # 真网卡、有网关的在前，虚拟的、加速器的在后。要开一次 PowerShell
    return lan_addresses()


def real(ip) -> bool:
    """这个地址是不是真网卡的。问不出来的当是：不为它换地方。要开一次 PowerShell。"""
    try:
        from apmap.bsm.lan import windows_lan_ranks
        return windows_lan_ranks().get(ip, 0) < 2
    except Exception:
        logger.warning("问不出是不是真网卡", exc_info=True)
        return True


def addresses() -> list:
    """手机多半连得上的在前。没连着家里的网是空的。只有一个的马上就有，好几个才去排先后。"""
    try:
        found = list(dict.fromkeys(filter(is_home, _mine())))
    except OSError:
        logger.warning("问不出这台电脑在家里的地址", exc_info=True)
        return []
    if len(found) < 2:
        return found
    try:
        first = [ip for ip in _ranked() if ip in found]
    except Exception:
        logger.warning("排不出哪个地址在前", exc_info=True)
        first = []
    return list(dict.fromkeys((*first, *found)))


def still_here(ip) -> bool | None:
    """这个地址还是不是这台电脑的。换了 Wi-Fi 就不是了。问不出来是 None。"""
    try:
        return ip in _mine()
    except OSError:
        return None
