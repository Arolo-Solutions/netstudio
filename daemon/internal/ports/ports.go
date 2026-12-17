// Package ports lists the host ports in use: the ports Docker publishes for
// containers, and the sockets of the host processes, read from /proc/net as `ss -ltnu`
// does. The inventory reports them so that NetStudio skips them when it allocates a port,
// and lab.deploy checks the ports of its topology against them before the deploy.
//
// Only the daemon's network namespace (the host's) is read: a port bound inside a container
// does not take a host port. The files are read from Proc, so tests use a fake /proc.
package ports

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"

	"netstudio/daemon/internal/docker"
)

// Protocols of a port.
const (
	TCP = "tcp"
	UDP = "udp"
)

// DefaultProc is where the kernel mounts procfs.
const DefaultProc = "/proc"

// labelClabLab is the containerlab label naming the lab of a container.
const labelClabLab = "containerlab"

// Bound is a host port in use and what holds it.
type Bound struct {
	Port     int
	Protocol string
	// Holder names the container ("container clab-demo-n1") or the process
	// ("nc (pid 1234)") holding the port, as the user reads it.
	Holder string
	// Container is the name of the holding container, empty for a host process; Lab is its
	// containerlab lab, empty when it belongs to none.
	Container string
	Lab       string
}

// Key is the port and protocol, as `20022/tcp`.
func (b Bound) Key() string {
	return Key(b.Port, b.Protocol)
}

// Key formats a port and protocol as `20022/tcp`.
func Key(port int, protocol string) string {
	return strconv.Itoa(port) + "/" + protocol
}

// Containers lists the containers of the host with their published ports (docker.Socket).
type Containers interface {
	ContainerList(ctx context.Context, labels map[string]string) ([]docker.Container, error)
}

// Lister reads the bound ports of the host.
type Lister struct {
	// Docker gives the published ports of the containers; nil reads the sockets only.
	Docker Containers
	// Proc is the procfs root (DefaultProc when empty).
	Proc string
}

// Bound returns one entry per port and protocol in use, sorted by protocol then port. A port
// Docker publishes for a container is held by that container, even when a docker-proxy
// process owns the socket; the other sockets are held by their process. An error means Docker
// or /proc could not be read; a host without /proc/net (not Linux) has no socket.
func (l *Lister) Bound(ctx context.Context) ([]Bound, error) {
	byKey := map[string]Bound{}
	if l.Docker != nil {
		containers, err := l.Docker.ContainerList(ctx, nil)
		if err != nil {
			return nil, fmt.Errorf("list the containers: %w", err)
		}
		for _, c := range containers {
			for _, p := range c.Ports {
				b := Bound{Port: p.HostPort, Protocol: p.Protocol, Holder: "container " + c.Name,
					Container: c.Name, Lab: c.Labels[labelClabLab]}
				if _, ok := byKey[b.Key()]; !ok && b.Port > 0 {
					byKey[b.Key()] = b
				}
			}
		}
	}
	sockets, err := l.sockets()
	if err != nil {
		return nil, err
	}
	var owners map[string]string
	for _, s := range sockets {
		key := Key(s.port, s.protocol)
		if _, ok := byKey[key]; ok {
			continue
		}
		if owners == nil {
			owners = l.socketOwners()
		}
		holder := owners[s.inode]
		if holder == "" {
			holder = "unknown process"
		}
		byKey[key] = Bound{Port: s.port, Protocol: s.protocol, Holder: holder}
	}
	out := make([]Bound, 0, len(byKey))
	for _, b := range byKey {
		out = append(out, b)
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].Protocol != out[j].Protocol {
			return out[i].Protocol < out[j].Protocol
		}
		return out[i].Port < out[j].Port
	})
	return out, nil
}

func (l *Lister) proc() string {
	if l.Proc == "" {
		return DefaultProc
	}
	return l.Proc
}

// socket is a socket of /proc/net holding a local port.
type socket struct {
	port     int
	protocol string
	inode    string
}

// tcpListen is the TCP_LISTEN state in /proc/net/tcp.
const tcpListen = "0A"

// sockets reads the listening TCP sockets and every UDP socket bound to a port, IPv4 and
// IPv6. A UDP socket in any state holds its port; a TCP one only while it listens (an
// outgoing connection's local port does not stop a bind on that port for listening).
func (l *Lister) sockets() ([]socket, error) {
	var out []socket
	for _, f := range []struct{ name, protocol string }{
		{"tcp", TCP}, {"tcp6", TCP}, {"udp", UDP}, {"udp6", UDP},
	} {
		list, err := readNet(filepath.Join(l.proc(), "net", f.name), f.protocol)
		if err != nil {
			return nil, err
		}
		out = append(out, list...)
	}
	return out, nil
}

// readNet parses one /proc/net file; a missing file (IPv6 off, not Linux) has no socket.
func readNet(path, protocol string) ([]socket, error) {
	file, err := os.Open(path)
	if errors.Is(err, fs.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, fmt.Errorf("read %s: %w", path, err)
	}
	defer file.Close()
	var out []socket
	scanner := bufio.NewScanner(file)
	first := true
	for scanner.Scan() {
		if first { // header line
			first = false
			continue
		}
		fields := strings.Fields(scanner.Text())
		if len(fields) < 10 {
			continue
		}
		if protocol == TCP && fields[3] != tcpListen {
			continue
		}
		colon := strings.LastIndexByte(fields[1], ':')
		if colon < 0 {
			continue
		}
		port, err := strconv.ParseUint(fields[1][colon+1:], 16, 16)
		if err != nil || port == 0 {
			continue
		}
		out = append(out, socket{port: int(port), protocol: protocol, inode: fields[9]})
	}
	if err := scanner.Err(); err != nil {
		return nil, fmt.Errorf("read %s: %w", path, err)
	}
	return out, nil
}

// socketOwners maps socket inodes to "<command> (pid <pid>)", from the file descriptors of
// every process (/proc/<pid>/fd/* -> socket:[<inode>]). Processes that end while being read,
// or whose descriptors cannot be read (the daemon not root), are skipped.
func (l *Lister) socketOwners() map[string]string {
	owners := map[string]string{}
	entries, err := os.ReadDir(l.proc())
	if err != nil {
		return owners
	}
	for _, e := range entries {
		pid := e.Name()
		if _, err := strconv.Atoi(pid); err != nil {
			continue
		}
		fdDir := filepath.Join(l.proc(), pid, "fd")
		fds, err := os.ReadDir(fdDir)
		if err != nil {
			continue
		}
		var name string
		for _, fd := range fds {
			target, err := os.Readlink(filepath.Join(fdDir, fd.Name()))
			if err != nil || !strings.HasPrefix(target, "socket:[") {
				continue
			}
			inode := strings.TrimSuffix(strings.TrimPrefix(target, "socket:["), "]")
			if _, ok := owners[inode]; ok {
				continue // shared with another process (a parent): keep the first one read
			}
			if name == "" {
				name = command(l.proc(), pid)
			}
			owners[inode] = fmt.Sprintf("%s (pid %s)", name, pid)
		}
	}
	return owners
}

// command is the command name of a process (/proc/<pid>/comm).
func command(proc, pid string) string {
	data, err := os.ReadFile(filepath.Join(proc, pid, "comm"))
	if name := strings.TrimSpace(string(data)); err == nil && name != "" {
		return name
	}
	return "process"
}
