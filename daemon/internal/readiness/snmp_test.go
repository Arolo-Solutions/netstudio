package readiness

import (
	"bytes"
	"context"
	"net"
	"testing"
	"time"
)

// TestSNMPGet: the request is the SNMPv2c GetRequest of sysDescr.0 of RFC 3416, BER encoded
// by hand here (community public, request id 0x01020304).
func TestSNMPGet(t *testing.T) {
	want := []byte{
		0x30, 0x29, 0x02, 0x01, 0x01, 0x04, 0x06, 'p', 'u', 'b', 'l', 'i', 'c',
		0xa0, 0x1c, 0x02, 0x04, 0x01, 0x02, 0x03, 0x04, 0x02, 0x01, 0x00, 0x02, 0x01, 0x00,
		0x30, 0x0e, 0x30, 0x0c, 0x06, 0x08, 0x2b, 0x06, 0x01, 0x02, 0x01, 0x01, 0x01, 0x00, 0x05, 0x00,
	}
	if got := SNMPGet("public", []byte{1, 2, 3, 4}); !bytes.Equal(got, want) {
		t.Errorf("request\n got % x\nwant % x", got, want)
	}
}

// TestSNMPProbe: an agent that answers the request id is up; one that stays silent (a wrong
// community) or answers another id is down within the timeout.
func TestSNMPProbe(t *testing.T) {
	for _, tc := range []struct {
		name   string
		answer func(req []byte) []byte
		want   bool
	}{
		{"answers", func(req []byte) []byte { return response(req[17:21]) }, true},
		{"other id", func([]byte) []byte { return response([]byte{9, 9, 9, 9}) }, false},
		{"silent", func([]byte) []byte { return nil }, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			conn, err := net.ListenPacket("udp", "127.0.0.1:0")
			if err != nil {
				t.Fatal(err)
			}
			defer conn.Close()
			go func() {
				buf := make([]byte, 1500)
				n, from, err := conn.ReadFrom(buf)
				if err != nil {
					return
				}
				if out := tc.answer(buf[:n]); out != nil {
					_, _ = conn.WriteTo(out, from)
				}
			}()
			p := &Prober{Port: conn.LocalAddr().(*net.UDPAddr).Port, Timeout: 300 * time.Millisecond}
			got := p.SNMP(context.Background(), []string{"127.0.0.1"})
			if got["127.0.0.1"] != tc.want {
				t.Errorf("got %v, want %v", got, tc.want)
			}
		})
	}
}

// response is a Response PDU to the request id, with a sysDescr value.
func response(id []byte) []byte {
	value := tlv(0x04, []byte("SRLinux-v25.10.5"))
	varbind := tlv(0x30, tlv(0x06, sysDescr), value)
	pdu := tlv(0xa2, tlv(0x02, id), []byte{0x02, 0x01, 0x00}, []byte{0x02, 0x01, 0x00}, tlv(0x30, varbind))
	return tlv(0x30, []byte{0x02, 0x01, 0x01}, tlv(0x04, []byte("public")), pdu)
}
