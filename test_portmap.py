import asyncio
import os
import struct
import tempfile
import unittest
from unittest import mock

import api
import portmap

DESCRIPTION = """<?xml version="1.0"?>
<root xmlns="urn:schemas-upnp-org:device-1-0"><device><deviceList><device><serviceList>
<service><serviceType>urn:schemas-upnp-org:service:Layer3Forwarding:1</serviceType><controlURL>/l3</controlURL></service>
<service><serviceType>urn:schemas-upnp-org:service:WANIPConnection:1</serviceType><controlURL>/ctl/IPConn</controlURL></service>
</serviceList></device></deviceList></device></root>"""


class FakeRouter(asyncio.DatagramProtocol):
    """Answers NAT-PMP as a router would."""

    def __init__(self, refuse=False):
        self.refuse, self.asked = refuse, []

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        self.asked.append(data)
        if data == b"\x00\x00":
            self.transport.sendto(struct.pack("!BBHI4s", 0, 128, 0, 1, bytes([47, 1, 2, 3])), addr)
        elif data[1] == 2:
            _, _, _, inside, outside, lease = struct.unpack("!BBHHHI", data)
            self.transport.sendto(struct.pack("!BBHIHHI", 0, 130, 2 if self.refuse else 0, 1, inside, outside + 1,
                                              lease), addr)


class PortMapTest(unittest.IsolatedAsyncioTestCase):
    def test_finds_the_router(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write("Iface\tDestination\tGateway\tFlags\n"
                    "eth0\t0001A8C0\t00000000\t0001\n"
                    "eth0\t00000000\t0101A8C0\t0003\n")
        try:
            with mock.patch.dict(os.environ, {"ROUTER_ADDRESS": ""}):
                self.assertEqual(portmap.gateway(f.name), "192.168.1.1")
            with mock.patch.dict(os.environ, {"ROUTER_ADDRESS": "10.0.0.1"}):
                self.assertEqual(portmap.gateway(f.name), "10.0.0.1")
        finally:
            os.unlink(f.name)

    def test_finds_where_to_ask_for_a_port(self):
        self.assertEqual(portmap.control(DESCRIPTION, "http://192.168.1.1:5000/rootDesc.xml"),
                         ("http://192.168.1.1:5000/ctl/IPConn", "urn:schemas-upnp-org:service:WANIPConnection:1"))
        self.assertIsNone(portmap.control("<root/>", "http://192.168.1.1/"))

    def test_tells_apps_only_public_addresses(self):
        self.assertTrue(portmap.public("47.1.2.3"))
        for address in ("192.168.1.5", "100.64.0.1", "127.0.0.1", "not an address", "::1"):
            self.assertFalse(portmap.public(address))

    async def router(self, refuse=False):
        loop = asyncio.get_running_loop()
        transport, router = await loop.create_datagram_endpoint(lambda: FakeRouter(refuse), local_addr=("127.0.0.1", 0))
        self.addCleanup(transport.close)
        return transport.get_extra_info("sockname")[1], router

    async def test_opens_the_port_with_nat_pmp(self):
        port, router = await self.router()
        reach = portmap.Reach(30052)
        with mock.patch.object(portmap, "NATPMP_PORT", port), mock.patch.object(portmap, "gateway", lambda: "127.0.0.1"), \
                mock.patch.object(portmap, "upnp_map", mock.AsyncMock(return_value=None)), \
                mock.patch.object(portmap, "echo", mock.AsyncMock(return_value=None)):
            await reach.open()
        self.assertEqual(reach.opened, "NAT-PMP")
        self.assertEqual(reach.addresses, ["47.1.2.3:30053"])
        self.assertEqual(struct.unpack("!BBHHHI", router.asked[-1])[3:5], (30052, 30052))

    async def test_says_when_the_router_would_not_open_it(self):
        port, _ = await self.router(refuse=True)
        reach = portmap.Reach(30052, "reelhound.example.com:30052")
        with mock.patch.object(portmap, "NATPMP_PORT", port), mock.patch.object(portmap, "gateway", lambda: "127.0.0.1"), \
                mock.patch.object(portmap, "upnp_map", mock.AsyncMock(return_value=None)), \
                mock.patch.object(portmap, "echo", mock.AsyncMock(return_value="47.9.9.9")):
            await reach.open()
        self.assertIsNone(reach.opened)
        self.assertEqual(reach.addresses, ["reelhound.example.com:30052", "47.9.9.9:30052"])

    def test_addresses_only_when_answering_outside_the_home(self):
        reach = portmap.Reach(30052)
        reach.address = "47.1.2.3"
        self.assertEqual(api.Api(None, {}, None, anywhere=True, public=reach).public, ["47.1.2.3:30052"])
        self.assertEqual(api.Api(None, {}, None, anywhere=False, public=reach).public, [])
        self.assertEqual(api.Api(None, {}, None, anywhere=True, public=["a:1", ""]).public, ["a:1"])


if __name__ == "__main__":
    unittest.main()
