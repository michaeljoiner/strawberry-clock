#!/usr/bin/python3
"""Answers "strawberry.local" on the home network.

The clock gets its address from the router (DHCP), so the address can change. This is a very
small mDNS responder: the Mac, the phone and deploy.sh can use the name strawberry.local and
get whatever address wlan0 has right now. One name, A records only, no service discovery.
Standard library only; started from /etc/inittab (release.sh setup).

    mdns.py [NAME]     NAME defaults to "strawberry"
"""
import fcntl
import select
import socket
import struct
import sys
import time

NAME = (sys.argv[1] if len(sys.argv) > 1 else "strawberry").lower()
FQDN = NAME + ".local"
IFACE = b"wlan0"
GROUP = "224.0.0.251"
PORT = 5353
TTL = 120
T_A, T_AAAA, T_NSEC, T_ANY = 1, 28, 47, 255


def iface_ip():
    """wlan0's IPv4 address, or None while Wi-Fi is down."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        return socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", IFACE))[20:24])
    except OSError:
        return None
    finally:
        s.close()


def open_socket(ip):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("", PORT))
    s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton(GROUP) + socket.inet_aton(ip))
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 0)
    return s


def read_name(data, pos):
    """-> (dotted lower-case name, position after it). Follows compression pointers."""
    labels, end, hops = [], None, 0
    while True:
        n = data[pos]
        if n == 0:
            pos += 1
            break
        if n & 0xC0 == 0xC0:
            if end is None:
                end = pos + 2
            pos = ((n & 0x3F) << 8) | data[pos + 1]
            hops += 1
            if hops > 10:
                raise ValueError("pointer loop")
            continue
        labels.append(data[pos + 1:pos + 1 + n].decode("ascii", "replace").lower())
        pos += 1 + n
    return ".".join(labels), (end if end is not None else pos)


def wire_name():
    return b"".join(bytes([len(p)]) + p.encode() for p in FQDN.split(".")) + b"\x00"


def record(rtype, rdata, flush=True):
    return wire_name() + struct.pack("!HHIH", rtype, 0x8001 if flush else 1, TTL, len(rdata)) + rdata


def answer_for(data, ip):
    """-> (answers, extra, query id, question, unicast?) for a query that asks for our name, else None."""
    if len(data) < 12:
        return None
    qid, flags, qd, _an, _ns, _ar = struct.unpack("!6H", data[:12])
    if flags & 0x8000 or qd == 0 or qd > 50:
        return None
    pos, want, unicast, question = 12, None, False, b""
    for _ in range(qd):
        name, nxt = read_name(data, pos)
        qtype, qclass = struct.unpack("!HH", data[nxt:nxt + 4])
        if name == FQDN and qtype in (T_A, T_AAAA, T_ANY) and want != T_A:
            want = T_A if qtype in (T_A, T_ANY) else T_AAAA
            unicast = unicast or bool(qclass & 0x8000)
            question = wire_name() + struct.pack("!HH", qtype, qclass & 0x7FFF)
        pos = nxt + 4
    if want is None:
        return None
    a = record(T_A, socket.inet_aton(ip))
    # "this name has an A record and nothing else", so a question for IPv6 is settled at once
    nsec = record(T_NSEC, wire_name() + b"\x00\x01\x40")
    answers, extra = ([a], [nsec]) if want == T_A else ([nsec], [a])
    return answers, extra, qid, question, unicast


def packet(answers, extra, qid=0, question=b""):
    head = struct.pack("!6H", qid, 0x8400, 1 if question else 0, len(answers), 0, len(extra))
    return head + question + b"".join(answers) + b"".join(extra)


def main():
    sock, ip, checked = None, None, 0.0
    while True:
        now = time.monotonic()
        if sock is None or now - checked > 30:
            checked = now
            cur = iface_ip()
            if cur != ip or sock is None:
                if sock is not None:
                    sock.close()
                    sock = None
                ip = cur
                if ip is None:
                    time.sleep(5)
                    continue
                try:
                    sock = open_socket(ip)
                    print("[MDNS] %s -> %s" % (FQDN, ip), flush=True)
                    for _ in range(2):  # announce, so caches of an old address are replaced
                        sock.sendto(packet([record(T_A, socket.inet_aton(ip))], []), (GROUP, PORT))
                        time.sleep(1)
                except OSError as e:
                    print("[MDNS] cannot open the socket: %s" % e, flush=True)
                    sock, ip = None, None
                    time.sleep(10)
                    continue
        ready, _, _ = select.select([sock], [], [], 30)
        if not ready:
            continue
        try:
            data, src = sock.recvfrom(9000)
            got = answer_for(data, ip)
            if got is None:
                continue
            answers, extra, qid, question, unicast = got
            if src[1] != PORT:  # an ordinary DNS client asking over multicast: answer it directly
                flat = [r[:len(wire_name()) + 2] + b"\x00\x01" + r[len(wire_name()) + 4:] for r in answers + extra]
                sock.sendto(packet(flat[:len(answers)], flat[len(answers):], qid, question), src)
            elif unicast:
                sock.sendto(packet(answers, extra), src)
            else:
                sock.sendto(packet(answers, extra), (GROUP, PORT))
        except (OSError, ValueError, IndexError, struct.error):
            checked = 0.0  # look at the interface again on the next round


if __name__ == "__main__":
    main()
