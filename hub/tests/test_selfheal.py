"""A monitor must be able to tell it is being heard, and the hub must only
hand out its cabled address. Tokens must never appear in a diagnostics report."""
from crymonitor.diagnostics import scrub
from crymonitor.main import UdpProtocol, pick_addresses
from crymonitor.protocol import ACK, build_audio, build_heartbeat


def test_cabled_address_is_the_only_one_handed_out():
    both = [("eth0", "192.168.1.60"), ("wlan0", "192.168.1.130")]
    assert pick_addresses(both) == ["192.168.1.60"]
    assert pick_addresses([("wlan0", "192.168.1.130")]) == ["192.168.1.130"]
    assert pick_addresses([("end0", "10.0.0.5"), ("wlan0", "10.0.0.9")]) == ["10.0.0.5"]
    assert pick_addresses([]) == []


class _Pipe:
    def __init__(self):
        self.beats, self.audio = [], []

    def on_heartbeat(self, hb, ip):
        self.beats.append((hb.node_id, ip))

    def on_audio(self, pkt):
        self.audio.append(pkt.seq)


class _Transport:
    def __init__(self):
        self.sent = []

    def sendto(self, data, addr):
        self.sent.append((data, addr))


def test_hub_answers_every_check_in_and_nothing_else():
    pipe, tr = _Pipe(), _Transport()
    proto = UdpProtocol(pipe)
    proto.connection_made(tr)
    who = ("192.168.1.77", 50123)
    proto.datagram_received(build_heartbeat("wren-abc123", -70, 12, "2.0.6"), who)
    assert pipe.beats == [("wren-abc123", "192.168.1.77")]
    assert tr.sent == [(ACK, who)]
    proto.datagram_received(build_audio(1, 30, "wren-abc123", b"\x00\x00" * 480), who)
    proto.datagram_received(b"junk", who)
    assert pipe.audio == [1] and len(tr.sent) == 1


def test_tokens_are_hidden_in_reports():
    line = "sudo: COMMAND=/usr/local/bin/wren-remote eyJhIjoiZjNkMTE0NTA2MTgzYjVkY2JkZWZkNzE0In0="
    out = scrub(line)
    assert "eyJ" not in out and out.endswith("wren-remote [hidden]")
    assert scrub("nothing secret here, eyJ short") == "nothing secret here, eyJ short"
