"""Opens the API's port on the home router by itself, and learns the home's public address.

Only used when API_ACCESS=anywhere. Asks the router with NAT-PMP (PCP's older form, which Apple and many routers speak)
and with UPnP, the way game consoles and Plex do. Routers that allow neither, or that have them turned off, need the port
forwarded by hand; /pair then says which. The mapping is renewed while the bot runs and lapses on its own when it stops.
Needs the bot on the machine's own network (network_mode: host in Docker), as routers only answer their own network.
"""
import asyncio
import ipaddress
import logging
import os
import re
import socket
import struct
import urllib.parse
import xml.etree.ElementTree as ET

import aiohttp

log = logging.getLogger("portmap")
LEASE = 3600  # seconds a mapping lasts unless renewed
RENEW = 1800
NATPMP_PORT = 5351
SERVICES = ("urn:schemas-upnp-org:service:WANIPConnection:2", "urn:schemas-upnp-org:service:WANIPConnection:1",
            "urn:schemas-upnp-org:service:WANPPPConnection:1")


def gateway(path="/proc/net/route"):
    """The router: the default route's next hop, or ROUTER_ADDRESS when set."""
    if os.environ.get("ROUTER_ADDRESS"):
        return os.environ["ROUTER_ADDRESS"]
    try:
        with open(path) as f:
            for line in f.readlines()[1:]:
                fields = line.split()
                if fields[1] == "00000000" and int(fields[3], 16) & 2:
                    return socket.inet_ntoa(struct.pack("<L", int(fields[2], 16)))
    except (OSError, IndexError, ValueError):
        pass
    return None


def public(address):
    """Only an address the internet can reach is worth telling apps."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return ip.version == 4 and ip.is_global


def local_address(towards):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((towards, 9))
        return s.getsockname()[0]


class NatPmp(asyncio.DatagramProtocol):
    def __init__(self):
        self.answer = asyncio.get_running_loop().create_future()

    def datagram_received(self, data, addr):
        if not self.answer.done():
            self.answer.set_result(data)


async def natpmp(router, request, timeout=1.0):
    loop = asyncio.get_running_loop()
    transport, protocol = await loop.create_datagram_endpoint(NatPmp, remote_addr=(router, NATPMP_PORT))
    try:
        for wait in (timeout, timeout * 2):  # UDP may be lost once
            transport.sendto(request)
            try:
                return await asyncio.wait_for(asyncio.shield(protocol.answer), wait)
            except asyncio.TimeoutError:
                continue
        return None
    finally:
        transport.close()


async def natpmp_map(router, port, lease=LEASE):
    """Returns (public address, outside port) or None."""
    answer = await natpmp(router, b"\x00\x00")
    if not answer or len(answer) < 12 or answer[1] != 128 or struct.unpack("!H", answer[2:4])[0] != 0:
        return None
    address = socket.inet_ntoa(answer[8:12])
    answer = await natpmp(router, struct.pack("!BBHHHI", 0, 2, 0, port, port, lease))
    if not answer or len(answer) < 16 or answer[1] != 130 or struct.unpack("!H", answer[2:4])[0] != 0:
        return None
    return address, struct.unpack("!H", answer[10:12])[0]


class Ssdp(asyncio.DatagramProtocol):
    def __init__(self):
        self.found = []

    def datagram_received(self, data, addr):
        match = re.search(rb"(?im)^location:\s*(\S+)", data)
        if match:
            self.found.append(match.group(1).decode(errors="ignore"))


async def ssdp(wait=2.0):
    """Where routers on the network describe themselves."""
    loop = asyncio.get_running_loop()
    transport, protocol = await loop.create_datagram_endpoint(Ssdp, local_addr=("0.0.0.0", 0))
    try:
        for kind in ("urn:schemas-upnp-org:device:InternetGatewayDevice:1",
                     "urn:schemas-upnp-org:device:InternetGatewayDevice:2"):
            transport.sendto((f'M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: "ssdp:discover"\r\n'
                              f"MX: 2\r\nST: {kind}\r\n\r\n").encode(), ("239.255.255.250", 1900))
        await asyncio.sleep(wait)
        return list(dict.fromkeys(protocol.found))
    finally:
        transport.close()


def control(description, location):
    """The address and kind of the router's WAN connection service, from its description."""
    root = ET.fromstring(description)
    for service in root.iter():
        if not service.tag.endswith("service"):
            continue
        fields = {child.tag.rsplit("}", 1)[-1]: (child.text or "").strip() for child in service}
        if fields.get("serviceType") in SERVICES and fields.get("controlURL"):
            return urllib.parse.urljoin(location, fields["controlURL"]), fields["serviceType"]
    return None


def soap(kind, action, **arguments):
    body = "".join(f"<{k}>{v}</{k}>" for k, v in arguments.items())
    return ('<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
            f'<u:{action} xmlns:u="{kind}">{body}</u:{action}></s:Body></s:Envelope>')


async def upnp_call(session, url, kind, action, **arguments):
    headers = {"Content-Type": 'text/xml; charset="utf-8"', "SOAPAction": f'"{kind}#{action}"'}
    async with session.post(url, data=soap(kind, action, **arguments), headers=headers) as r:
        return r.status, await r.text()


async def upnp_map(port, lease=LEASE):
    """Returns (public address, outside port) or None."""
    timeout = aiohttp.ClientTimeout(total=5)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for location in await ssdp():
            host = urllib.parse.urlsplit(location).hostname
            try:
                if not host or not ipaddress.ip_address(host).is_private:
                    continue  # a router describes itself on the home network
                async with session.get(location) as r:
                    found = control(await r.text(), location)
                if not found:
                    continue
                url, kind = found
                mine = local_address(host)
                for time in (lease, 0):  # some routers only take mappings that never lapse
                    status, _ = await upnp_call(
                        session, url, kind, "AddPortMapping", NewRemoteHost="", NewExternalPort=port,
                        NewProtocol="TCP", NewInternalPort=port, NewInternalClient=mine, NewEnabled=1,
                        NewPortMappingDescription="Reelhound", NewLeaseDuration=time)
                    if status == 200:
                        break
                else:
                    continue
                status, text = await upnp_call(session, url, kind, "GetExternalIPAddress")
                match = re.search(r"<NewExternalIPAddress>\s*([^<\s]+)", text)
                return (match.group(1) if match else None), port
            except (aiohttp.ClientError, asyncio.TimeoutError, ET.ParseError, OSError, ValueError) as e:
                log.info("router at %s did not open the port: %s", host, e)
    return None


async def echo():
    """The home's public address as the internet sees it, when the router would not say."""
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
            async with session.get("https://api.ipify.org") as r:
                text = (await r.text()).strip()
                return text if public(text) else None
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
        return None


class Reach:
    """How apps outside the home reach the bot: kept up to date while it runs."""

    def __init__(self, port, given=""):
        self.port, self.given = port, given  # given: PUBLIC_ADDRESS, used as is
        self.outside = port
        self.opened = None  # "UPnP" or "NAT-PMP" once the router opened the port
        self.address = None  # the home's public address

    @property
    def addresses(self):
        found = [f"{self.address}:{self.outside}"] if self.address else []
        return list(dict.fromkeys(([self.given] if self.given else []) + found))

    async def open(self):
        self.outside = self.port
        router = gateway()
        mapped = None
        try:
            if router:
                mapped = await natpmp_map(router, self.port)
                how = "NAT-PMP"
            if not mapped:
                mapped = await upnp_map(self.port)
                how = "UPnP"
        except OSError as e:
            log.info("could not ask the router: %s", e)
        self.opened = how if mapped else None
        if mapped:
            self.outside = mapped[1]
        address = mapped[0] if mapped and mapped[0] and public(mapped[0]) else await echo()
        self.address = address or self.address
        log.info("outside the home: %s, port %s %s", self.address or "address unknown", self.outside,
                 f"opened by the router ({self.opened})" if self.opened else "not opened by the router")

    async def keep(self):
        while True:
            try:
                await self.open()
            except Exception:  # never stop the bot over this
                log.exception("could not open the port")
            await asyncio.sleep(RENEW)
