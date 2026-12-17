package terminal

import (
	"crypto/ed25519"
	"crypto/rand"
	"encoding/binary"
	"io"
	"net"
	"strings"
	"sync"
	"testing"

	"golang.org/x/crypto/ssh"
)

// fakeNode is an in-process SSH server that plays a network CLI: a banner, a prompt, the
// echo of what is typed, "enable" with a password, "show <x>" answered, "exit".
type fakeNode struct {
	t        *testing.T
	user     string
	password string
	// prompt is the hostname; level ">" or "#" the prompt a sign-in lands at.
	hostname string
	level    string
	// escape wraps the prompt in colour codes, as SR Linux does.
	escape bool
	// deaf leaves the keepalives without an answer (a node that hangs).
	deaf bool
	// keepalives counts the keepalive requests received.
	keepalives int

	listener    net.Listener
	fingerprint string

	mu      sync.Mutex
	pty     [2]int // cols, rows of the pty-req
	resizes [][2]int
	typed   strings.Builder
	logins  int
}

func newFakeNode(t *testing.T, user, password, hostname, level string) *fakeNode {
	t.Helper()
	node := &fakeNode{t: t, user: user, password: password, hostname: hostname, level: level}
	_, private, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	signer, err := ssh.NewSignerFromKey(private)
	if err != nil {
		t.Fatal(err)
	}
	node.fingerprint = ssh.FingerprintSHA256(signer.PublicKey())
	config := &ssh.ServerConfig{
		PasswordCallback: func(meta ssh.ConnMetadata, pass []byte) (*ssh.Permissions, error) {
			if meta.User() == node.user && string(pass) == node.password {
				node.mu.Lock()
				node.logins++
				node.mu.Unlock()
				return nil, nil
			}
			return nil, io.ErrUnexpectedEOF
		},
	}
	config.AddHostKey(signer)
	node.listener, err = net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = node.listener.Close() })
	go node.serve(config)
	return node
}

// address returns host and port of the server.
func (n *fakeNode) address() (string, int) {
	addr := n.listener.Addr().(*net.TCPAddr)
	return addr.IP.String(), addr.Port
}

func (n *fakeNode) serve(config *ssh.ServerConfig) {
	for {
		conn, err := n.listener.Accept()
		if err != nil {
			return
		}
		go func() {
			sshConn, channels, requests, err := ssh.NewServerConn(conn, config)
			if err != nil {
				_ = conn.Close()
				return
			}
			defer sshConn.Close()
			go func() {
				for req := range requests {
					n.mu.Lock()
					if req.Type == "keepalive@openssh.com" {
						n.keepalives++
					}
					deaf := n.deaf
					n.mu.Unlock()
					if req.WantReply && !deaf {
						_ = req.Reply(false, nil)
					}
				}
			}()
			for newChannel := range channels {
				if newChannel.ChannelType() != "session" {
					_ = newChannel.Reject(ssh.UnknownChannelType, "no")
					continue
				}
				channel, reqs, err := newChannel.Accept()
				if err != nil {
					return
				}
				go n.session(channel, reqs)
			}
		}()
	}
}

func (n *fakeNode) session(channel ssh.Channel, requests <-chan *ssh.Request) {
	for req := range requests {
		switch req.Type {
		case "pty-req":
			// string term, uint32 cols, uint32 rows, ...
			termLen := binary.BigEndian.Uint32(req.Payload)
			rest := req.Payload[4+termLen:]
			n.mu.Lock()
			n.pty = [2]int{int(binary.BigEndian.Uint32(rest)), int(binary.BigEndian.Uint32(rest[4:]))}
			n.mu.Unlock()
			_ = req.Reply(true, nil)
		case "window-change":
			n.mu.Lock()
			n.resizes = append(n.resizes, [2]int{int(binary.BigEndian.Uint32(req.Payload)), int(binary.BigEndian.Uint32(req.Payload[4:]))})
			n.mu.Unlock()
		case "shell":
			_ = req.Reply(true, nil)
			go n.cli(channel)
		default:
			_ = req.Reply(false, nil)
		}
	}
}

func (n *fakeNode) prompt(level string) string {
	if n.escape {
		return "\r\n--{ running }--[  ]--\r\n\x1b[1mA:" + n.hostname + level + " \x1b[0m"
	}
	return "\r\n" + n.hostname + level + " "
}

// cli plays the shell: echo each character, run a line on Enter.
func (n *fakeNode) cli(channel ssh.Channel) {
	defer channel.Close()
	level := n.level
	_, _ = io.WriteString(channel, "Welcome to the lab\r\n"+n.prompt(level))
	var line strings.Builder
	askingPassword := false
	// "ask <n>" asks "Continue? (y/n)" n times, then prints the answers it got.
	asking, answers := 0, []string(nil)
	buffer := make([]byte, 1024)
	for {
		count, err := channel.Read(buffer)
		if err != nil {
			return
		}
		for _, b := range buffer[:count] {
			n.mu.Lock()
			n.typed.WriteByte(b)
			n.mu.Unlock()
			if b != '\r' && b != '\n' { // ssh-client ends a command with \n
				line.WriteByte(b)
				if !askingPassword {
					_, _ = channel.Write([]byte{b})
				}
				continue
			}
			command := strings.TrimSpace(line.String())
			line.Reset()
			switch {
			case asking > 0:
				answers = append(answers, command)
				asking--
				if asking > 0 {
					_, _ = io.WriteString(channel, "\r\nContinue? (y/n)")
				} else {
					_, _ = io.WriteString(channel, "\r\nanswers:"+strings.Join(answers, ",")+n.prompt(level))
				}
			case strings.HasPrefix(command, "ask ") && len(command) == 5 && command[4] >= '1' && command[4] <= '9':
				asking, answers = int(command[4]-'0'), nil
				_, _ = io.WriteString(channel, "\r\nContinue? (y/n)")
			case askingPassword:
				askingPassword = false
				if command == n.password {
					level = "#"
				} else {
					_, _ = io.WriteString(channel, "\r\n% Bad secret")
				}
				_, _ = io.WriteString(channel, n.prompt(level))
			case command == "enable":
				askingPassword = true
				_, _ = io.WriteString(channel, "\r\nPassword: ")
			case command == "exit":
				_, _ = io.WriteString(channel, "\r\nbye\r\n")
				_, _ = channel.SendRequest("exit-status", false, []byte{0, 0, 0, 0})
				return
			case strings.HasPrefix(command, "show "):
				_, _ = io.WriteString(channel, "\r\nout:"+strings.TrimPrefix(command, "show ")+n.prompt(level))
			default:
				_, _ = io.WriteString(channel, n.prompt(level))
			}
		}
	}
}

func (n *fakeNode) typedText() string {
	n.mu.Lock()
	defer n.mu.Unlock()
	return n.typed.String()
}

func (n *fakeNode) ptySize() [2]int {
	n.mu.Lock()
	defer n.mu.Unlock()
	return n.pty
}

func (n *fakeNode) lastResize() [2]int {
	n.mu.Lock()
	defer n.mu.Unlock()
	if len(n.resizes) == 0 {
		return [2]int{}
	}
	return n.resizes[len(n.resizes)-1]
}
