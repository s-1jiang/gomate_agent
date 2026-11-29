import ipaddress
import socket
import threading
import time


class ClientAddressResolver:
    """Only an explicitly trusted peer may supply Nginx's overwritten X-Real-IP."""

    def __init__(self, settings):
        self.settings = settings
        self.cache, self.lock = {}, threading.Lock()

    @staticmethod
    def parse(value):
        address = ipaddress.ip_address(value)
        return (
            address.ipv4_mapped
            if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped
            else address
        )

    def trusted(self, peer):
        for value in self.settings.trusted_proxy_cidrs.split(","):
            if value.strip() and peer in ipaddress.ip_network(value.strip(), strict=False):
                return True
        for host in filter(None, self.settings.trusted_proxy_hosts.split(",")):
            with self.lock:
                expires, addresses = self.cache.get(host, (0, set()))
                if expires <= time.monotonic():
                    try:
                        addresses = {
                            self.parse(row[4][0])
                            for row in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
                        }
                    except (OSError, ValueError):
                        addresses = set()
                    self.cache[host] = (time.monotonic() + 5, addresses)
            if peer in addresses:
                return True
        return False

    def resolve(self, request):
        try:
            peer = self.parse(request.client.host) if request.client else None
        except ValueError:
            peer = None
        if peer is None:
            return "unknown"
        header = request.headers.get("X-Real-IP", "")
        if header and len(header) <= 64 and self.trusted(peer):
            try:
                return str(self.parse(header))
            except ValueError:
                pass
        return str(peer)
