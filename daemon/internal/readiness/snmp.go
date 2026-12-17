package readiness

import (
	"bytes"
	"context"
	"crypto/rand"
	"net"
	"strconv"
)

// SNMP limits: the check of the collector, one GET of sysDescr.0.
const (
	// SNMPPort is the SNMP agent port probed on the management address.
	SNMPPort = 161
	// SNMPCommunity is the SNMPv2c community of the probe: the read community of the
	// containerlab default configurations.
	SNMPCommunity = "public"
	// snmpReadMax is the most bytes read from the answer.
	snmpReadMax = 1500
)

// sysDescr is the OID 1.3.6.1.2.1.1.1.0, BER encoded.
var sysDescr = []byte{0x2b, 0x06, 0x01, 0x02, 0x01, 0x01, 0x01, 0x00}

// SNMP sends an SNMPv2c GET of sysDescr.0 to port 161/udp of each address, at most Parallel at
// a time, and returns whether an SNMP answer to that request came back within the timeout. As
// in the collector, only an answer proves the agent is there and takes the community: a UDP
// port does not refuse, and a wrong community is a timeout.
func (p *Prober) SNMP(ctx context.Context, addrs []string) map[string]bool {
	return p.each(ctx, addrs, p.snmp)
}

// snmp sends the GET to addr and waits for its answer.
func (p *Prober) snmp(ctx context.Context, addr string) bool {
	timeout := p.Timeout
	if timeout <= 0 {
		timeout = Timeout
	}
	port := p.Port
	if port <= 0 {
		port = SNMPPort
	}
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	dial := p.Dial
	if dial == nil {
		dial = (&net.Dialer{}).DialContext
	}
	conn, err := dial(ctx, "udp", net.JoinHostPort(addr, strconv.Itoa(port)))
	if err != nil {
		return false
	}
	defer conn.Close()
	if deadline, ok := ctx.Deadline(); ok {
		_ = conn.SetDeadline(deadline)
	}
	id := make([]byte, 4)
	if _, err := rand.Read(id); err != nil {
		return false
	}
	id[0] &= 0x7f // a positive INTEGER
	if _, err := conn.Write(SNMPGet(SNMPCommunity, id)); err != nil {
		return false
	}
	buf := make([]byte, snmpReadMax)
	for {
		n, err := conn.Read(buf)
		if err != nil {
			return false
		}
		if IsSNMPAnswer(buf[:n], id) {
			return true
		}
	}
}

// SNMPGet returns an SNMPv2c GetRequest of sysDescr.0 with the 4-byte request id.
func SNMPGet(community string, id []byte) []byte {
	varbind := tlv(0x30, tlv(0x06, sysDescr), []byte{0x05, 0x00})
	pdu := tlv(0xa0, tlv(0x02, id), []byte{0x02, 0x01, 0x00}, []byte{0x02, 0x01, 0x00}, tlv(0x30, varbind))
	return tlv(0x30, []byte{0x02, 0x01, 0x01}, tlv(0x04, []byte(community)), pdu)
}

// IsSNMPAnswer reports whether data is an SNMP message holding a Response PDU (0xa2) to the
// request id: any answer, an error status included, proves the agent took the request.
func IsSNMPAnswer(data, id []byte) bool {
	if len(data) < 2 || data[0] != 0x30 {
		return false
	}
	at := bytes.IndexByte(data, 0xa2)
	return at > 0 && bytes.Contains(data[at:], append([]byte{0x02, byte(len(id))}, id...))
}

// tlv encodes a BER tag, the length of the parts and the parts (short or long length form).
func tlv(tag byte, parts ...[]byte) []byte {
	body := bytes.Join(parts, nil)
	out := []byte{tag}
	switch n := len(body); {
	case n < 0x80:
		out = append(out, byte(n))
	case n < 0x100:
		out = append(out, 0x81, byte(n))
	default:
		out = append(out, 0x82, byte(n>>8), byte(n))
	}
	return append(out, body...)
}
