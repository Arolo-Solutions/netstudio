// Package terminal runs the web terminals of the lab nodes:
// an interactive shell on a node, relayed to the browser through NetStudio.
//
// A terminal.session job carries a Spec. Routers and firewalls get an SSH session from the
// host to the management address of the node (golang.org/x/crypto/ssh: password, then
// keyboard-interactive, a PTY of the browser's size), signed in with the node credentials;
// the per-OS prompt of github.com/Arolo-Solutions/ssh-client (netos drivers) tells when the CLI is
// ready and whether an IOS-like box needs "enable". ssh-client itself runs commands (a PTY of
// 512 columns, paging turned off): it has no interactive mode, so only its drivers are used.
// Apps get a shell in their container (docker exec), with no credentials. The Console
// is the serial console of a vrnetlab node (console.go), or for a
// native kind the CLI of the node in its container (docker exec of the template's command).
//
// The Manager multiplexes every session of the host on one long-poll for their input and one
// call for their output (api.TerminalPoll, api.TerminalOutput).
package terminal

import (
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"

	ssh_netos "github.com/Arolo-Solutions/ssh-client/netos"
	"github.com/Arolo-Solutions/ssh-client/netos/generic"
)

// Methods of a session.
const (
	MethodSSH     = "ssh"
	MethodExec    = "exec"
	MethodConsole = "console"
	MethodCLI     = "cli"
	MethodCapture = "capture"
)

// Bounds of the command of a CLI console.
const (
	MaxCommandArgs = 16
	MaxCommandArg  = 256
)

// Bounds of a session the payload cannot raise.
const (
	// DefaultConnectTimeout bounds the connection and the sign-in.
	DefaultConnectTimeout = 30 * time.Second
	// MaxSessionLength ends a session whatever NetStudio says (it ends them before).
	MaxSessionLength = 12 * time.Hour
	// MinCols and friends bound the terminal size.
	MinCols, MaxCols = 10, 500
	MinRows, MaxRows = 4, 200
)

// Spec is the payload of a terminal.session job (tests/contract/terminals.json).
type Spec struct {
	SessionID int64  `json:"session_id"`
	Method    string `json:"method"`
	Lab       string `json:"lab"`
	Node      string `json:"node"`
	Kind      string `json:"kind"`
	// Container is the containerlab container of the node, clab-<lab>-<node>: the docker
	// exec target, and where the address is read when Address is empty.
	Container string `json:"container"`
	// ContainerID is the Docker id of that container when NetStudio knows it: docker exec
	// targets it rather than the name, so a container of another lab that took the name since
	// (a lab started by hand) is never entered.
	ContainerID string `json:"container_id"`
	Address     string `json:"address"`
	Port        int    `json:"port"`
	Username    string `json:"username"`
	Password    string `json:"password"`
	// KnownHostKey is the SHA256 fingerprint the node presented in the previous session of
	// the same container, "" when there was none.
	KnownHostKey   string `json:"known_host_key"`
	Cols           int    `json:"cols"`
	Rows           int    `json:"rows"`
	MaxSeconds     int    `json:"max_seconds"`
	ConnectSeconds int    `json:"connect_seconds"`
	// Command is the CLI a cli console runs in the container (the template's console
	// command, as words): only for MethodCLI.
	Command []string `json:"command,omitempty"`
	// Interface, Filter and MaxBytes are the capture of MethodCapture:
	// the interface in the container, the tcpdump filter ("" for none), the largest pcap.
	Interface string `json:"interface,omitempty"`
	Filter    string `json:"filter,omitempty"`
	MaxBytes  int64  `json:"max_bytes,omitempty"`
}

// ErrInvalid is a payload the daemon cannot run.
var ErrInvalid = errors.New("invalid job")

// ParseSpec decodes and checks a terminal.session payload.
func ParseSpec(payload json.RawMessage) (Spec, error) {
	var spec Spec
	if err := json.Unmarshal(payload, &spec); err != nil {
		return Spec{}, fmt.Errorf("%w: %v", ErrInvalid, err)
	}
	if spec.SessionID <= 0 {
		return Spec{}, fmt.Errorf("%w: no session_id", ErrInvalid)
	}
	switch spec.Method {
	case MethodSSH:
		if spec.Address == "" && spec.Container == "" {
			return Spec{}, fmt.Errorf("%w: no address and no container", ErrInvalid)
		}
		if spec.Username == "" {
			return Spec{}, fmt.Errorf("%w: no username for SSH", ErrInvalid)
		}
		if spec.Port == 0 {
			spec.Port = 22
		}
		if spec.Port < 1 || spec.Port > 65535 {
			return Spec{}, fmt.Errorf("%w: port %d", ErrInvalid, spec.Port)
		}
	case MethodExec, MethodConsole, MethodCLI, MethodCapture:
		if spec.Container == "" && spec.ContainerID == "" {
			return Spec{}, fmt.Errorf("%w: no container", ErrInvalid)
		}
	default:
		return Spec{}, fmt.Errorf("%w: method %q is not one of %q, %q, %q, %q, %q", ErrInvalid, spec.Method,
			MethodSSH, MethodExec, MethodConsole, MethodCLI, MethodCapture)
	}
	if spec.Method == MethodCapture {
		if !interfaceName.MatchString(spec.Interface) {
			return Spec{}, fmt.Errorf("%w: interface %q", ErrInvalid, spec.Interface)
		}
		if len(spec.Filter) > MaxFilterLength || !printable(spec.Filter) {
			return Spec{}, fmt.Errorf("%w: the filter must be printable text of at most %d characters", ErrInvalid, MaxFilterLength)
		}
		if spec.MaxBytes <= 0 || spec.MaxBytes > MaxCaptureBytes {
			spec.MaxBytes = MaxCaptureBytes
		}
	} else if spec.Interface != "" || spec.Filter != "" {
		return Spec{}, fmt.Errorf("%w: an interface and a filter are only for a capture", ErrInvalid)
	}
	if spec.Method == MethodCLI {
		if len(spec.Command) == 0 || len(spec.Command) > MaxCommandArgs {
			return Spec{}, fmt.Errorf("%w: a CLI console needs a command of 1 to %d words", ErrInvalid, MaxCommandArgs)
		}
		for _, arg := range spec.Command {
			if arg == "" || len(arg) > MaxCommandArg || strings.ContainsRune(arg, 0) {
				return Spec{}, fmt.Errorf("%w: command word %q", ErrInvalid, arg)
			}
		}
	} else if len(spec.Command) > 0 {
		return Spec{}, fmt.Errorf("%w: a command is only for a CLI console", ErrInvalid)
	}
	spec.Cols = clamp(spec.Cols, MinCols, MaxCols, 80)
	spec.Rows = clamp(spec.Rows, MinRows, MaxRows, 24)
	return spec, nil
}

// printable says text is printable ASCII (a tcpdump filter).
func printable(text string) bool {
	for _, r := range text {
		if r < 0x20 || r > 0x7e {
			return false
		}
	}
	return true
}

// what names the session in the job log: Terminal, Console or Capture.
func (s Spec) what() string {
	switch s.Method {
	case MethodConsole, MethodCLI:
		return "Console"
	case MethodCapture:
		return "Capture"
	}
	return "Terminal"
}

// MaxLength is how long the session may last: max_seconds, at most MaxSessionLength.
func (s Spec) MaxLength() time.Duration {
	if s.MaxSeconds <= 0 || time.Duration(s.MaxSeconds)*time.Second > MaxSessionLength {
		return MaxSessionLength
	}
	return time.Duration(s.MaxSeconds) * time.Second
}

// ConnectTimeout bounds the connection and sign-in: connect_seconds, else the default.
func (s Spec) ConnectTimeout() time.Duration {
	if s.ConnectSeconds <= 0 || s.ConnectSeconds > 120 {
		return DefaultConnectTimeout
	}
	return time.Duration(s.ConnectSeconds) * time.Second
}

// clamp bounds v to [low, high]; 0 or less takes def.
func clamp(v, low, high, def int) int {
	if v <= 0 {
		return def
	}
	return min(max(v, low), high)
}

// netosKeys maps a containerlab kind (and its short aliases) to the ssh-client driver of its
// CLI. A kind without one (FortiGate, PAN-OS, Linux) gets the generic driver: a prompt that
// ends with #, > or $.
var netosKeys = map[string]string{
	"nokia_srlinux": ssh_netos.SrLinuxKey, "srl": ssh_netos.SrLinuxKey,
	"arista_ceos": ssh_netos.EosKey, "ceos": ssh_netos.EosKey,
	"cisco_xrd": ssh_netos.IosXRKey, "xrd": ssh_netos.IosXRKey, "cisco_xrv9k": ssh_netos.IosXRKey,
	"cisco_n9kv":   ssh_netos.NxOsKey,
	"cisco_c8000v": ssh_netos.IosXEKey, "cisco_csr1000v": ssh_netos.IosXEKey, "cisco_cat9kv": ssh_netos.IosXEKey,
	"juniper_crpd": ssh_netos.JunosKey, "juniper_vjunosrouter": ssh_netos.JunosKey,
	"juniper_vjunosswitch": ssh_netos.JunosKey, "juniper_vmx": ssh_netos.JunosKey,
	"nokia_sros": ssh_netos.SrOsKey, "mikrotik_ros": ssh_netos.RouterOSKey,
}

// enableKinds are the drivers of the CLIs that sign some users in at a ">" prompt and need
// "enable" for the privileged one.
var enableKinds = map[string]bool{ssh_netos.IosXEKey: true, ssh_netos.EosKey: true, ssh_netos.NxOsKey: true}

// Driver returns the ssh-client driver of kind and its key ("" for the generic one).
func Driver(kind string) (ssh_netos.Netos, string) {
	key := netosKeys[strings.ToLower(kind)]
	if key == "" {
		return generic.New(), ""
	}
	if driver := ssh_netos.GetNetos(key); driver != nil {
		return driver, key
	}
	return generic.New(), ""
}
