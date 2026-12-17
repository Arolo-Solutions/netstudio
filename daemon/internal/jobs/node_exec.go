package jobs

import (
	"context"
	"errors"
	"fmt"
	"math"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/docker"
	"netstudio/daemon/internal/terminal"
)

// NodeExec runs commands on several nodes of a lab ("Run command"):
// routers and firewalls in their CLI over SSH with the node login, as the web
// terminal signs in; apps in their container (docker exec sh -c). A read job: it takes no
// lab lock.
const NodeExec = "node.exec"

// Bounds of node.exec.
const (
	maxExecCommands      = 20
	maxExecCommandLength = 500
	maxExecNodes         = 32
	// execParallel is how many nodes run at the same time.
	execParallel = 8
	// Timeout of a node, connection included: timeout_seconds within these bounds, the
	// default when the payload has none.
	minExecTimeout     = 5
	maxExecTimeout     = 300
	defaultExecTimeout = 60
	// maxExecOutput is the most bytes of output a node gives, the cut line included.
	maxExecOutput = 64 << 10
)

// execSecond is the unit of timeout_seconds (shorter in the tests).
var execSecond = time.Second

// execCutLine ends an output cut at maxExecOutput.
const execCutLine = "[output cut at 64 KB]\n"

// NodeSSH runs commands on a node over SSH (terminal.SSH).
type NodeSSH interface {
	RunCommands(ctx context.Context, spec terminal.Spec, commands []string) (terminal.CommandsRun, error)
}

// execNode is one node of the node.exec payload. The SSH fields are those of a terminal
// session (terminal.Spec); an exec node has only its container.
type execNode struct {
	Node         string `json:"node"`
	Method       string `json:"method"`
	Kind         string `json:"kind"`
	Container    string `json:"container"`
	ContainerID  string `json:"container_id"`
	Address      string `json:"address,omitempty"`
	Port         int    `json:"port,omitempty"`
	Username     string `json:"username,omitempty"`
	Password     string `json:"password,omitempty"`
	KnownHostKey string `json:"known_host_key,omitempty"`
}

// execPayload is the payload of node.exec, the sealed part (passwords, mask) merged back by
// NetStudio.
type execPayload struct {
	Lab            string     `json:"lab"`
	Commands       []string   `json:"commands"`
	TimeoutSeconds int        `json:"timeout_seconds"`
	Nodes          []execNode `json:"nodes"`
	Mask           []string   `json:"mask,omitempty"`
}

// ExecNodeResult is what one node gave. HostKey is the fingerprint an SSH node presented
// (a change from known_host_key is reported, not refused: lab images are rebuilt).
type ExecNodeResult struct {
	Node    string  `json:"node"`
	OK      bool    `json:"ok"`
	Output  string  `json:"output"`
	Error   string  `json:"error"`
	Seconds float64 `json:"seconds"`
	HostKey string  `json:"host_key"`
}

// ExecResult is the result of node.exec: one entry per node, in the order of the payload.
type ExecResult struct {
	Nodes []ExecNodeResult `json:"nodes"`
}

// readExecPayload decodes and checks a node.exec payload, the timeout clamped.
func readExecPayload(job api.Job) (execPayload, error) {
	var p execPayload
	if err := decode(job, &p, &p.Lab); err != nil {
		return p, err
	}
	if len(p.Commands) == 0 || len(p.Commands) > maxExecCommands {
		return p, fmt.Errorf("%w: 1 to %d commands", ErrInvalidPayload, maxExecCommands)
	}
	for _, c := range p.Commands {
		if n := utf8.RuneCountInString(c); n == 0 || n > maxExecCommandLength || strings.ContainsRune(c, 0) {
			return p, fmt.Errorf("%w: a command is 1 to %d characters, without NUL", ErrInvalidPayload, maxExecCommandLength)
		}
	}
	if len(p.Nodes) == 0 || len(p.Nodes) > maxExecNodes {
		return p, fmt.Errorf("%w: 1 to %d nodes", ErrInvalidPayload, maxExecNodes)
	}
	seen := map[string]bool{}
	for i, n := range p.Nodes {
		if n.Node == "" {
			return p, fmt.Errorf("%w: node %d has no name", ErrInvalidPayload, i+1)
		}
		if seen[n.Node] {
			return p, fmt.Errorf("%w: node %s is given twice", ErrInvalidPayload, n.Node)
		}
		seen[n.Node] = true
		switch n.Method {
		case terminal.MethodSSH:
			if n.Address == "" && n.Container == "" {
				return p, fmt.Errorf("%w: node %s has no address and no container", ErrInvalidPayload, n.Node)
			}
			if n.Username == "" {
				return p, fmt.Errorf("%w: node %s has no username for SSH", ErrInvalidPayload, n.Node)
			}
			if n.Port == 0 {
				p.Nodes[i].Port = 22
			} else if n.Port < 1 || n.Port > 65535 {
				return p, fmt.Errorf("%w: node %s: port %d", ErrInvalidPayload, n.Node, n.Port)
			}
		case terminal.MethodExec:
			if n.Container == "" && n.ContainerID == "" {
				return p, fmt.Errorf("%w: node %s has no container", ErrInvalidPayload, n.Node)
			}
		default:
			return p, fmt.Errorf("%w: node %s: method %q is not %q or %q", ErrInvalidPayload, n.Node, n.Method,
				terminal.MethodSSH, terminal.MethodExec)
		}
	}
	switch {
	case p.TimeoutSeconds <= 0:
		p.TimeoutSeconds = defaultExecTimeout
	default:
		p.TimeoutSeconds = min(max(p.TimeoutSeconds, minExecTimeout), maxExecTimeout)
	}
	return p, nil
}

// nodeExec runs node.exec: the commands on each node, execParallel nodes at a time, each
// bounded by timeout_seconds. A node that fails is reported in its result; the job fails
// only on a payload it cannot run.
func (l *Labs) nodeExec(ctx context.Context, job api.Job, out Output) (any, error) {
	p, err := readExecPayload(job)
	if err != nil {
		return nil, err
	}
	timeout := time.Duration(p.TimeoutSeconds) * execSecond
	results := make([]ExecNodeResult, len(p.Nodes))
	slots := make(chan struct{}, execParallel)
	var wg sync.WaitGroup
	for i, n := range p.Nodes {
		wg.Add(1)
		go func() {
			defer wg.Done()
			select {
			case slots <- struct{}{}:
			case <-ctx.Done():
				results[i] = ExecNodeResult{Node: n.Node, Error: "the job was cancelled before the node ran"}
				return
			}
			defer func() { <-slots }()
			results[i] = l.execOnNode(ctx, p, n, timeout)
		}()
	}
	wg.Wait()
	failed := 0
	for _, r := range results {
		if !r.OK {
			failed++
		}
	}
	out.Log("%d commands on %d nodes: %d ok, %d failed", len(p.Commands), len(p.Nodes), len(p.Nodes)-failed, failed)
	return ExecResult{Nodes: results}, nil
}

// execOnNode runs the commands on one node, bounded by timeout, and returns its result with
// the output cut and masked.
func (l *Labs) execOnNode(ctx context.Context, p execPayload, n execNode, timeout time.Duration) ExecNodeResult {
	start := time.Now()
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	var output, hostKey string
	var err error
	if n.Method == terminal.MethodSSH {
		output, hostKey, err = l.execSSH(ctx, p, n, timeout)
	} else {
		output, err = l.execInContainer(ctx, p, n)
	}
	if err != nil && ctx.Err() != nil && errors.Is(ctx.Err(), context.DeadlineExceeded) {
		err = fmt.Errorf("%s did not finish within %d s", n.Node, p.TimeoutSeconds)
	}
	result := ExecNodeResult{
		Node:    n.Node,
		OK:      err == nil,
		Output:  cutOutput(maskValues(strings.ToValidUTF8(output, "�"), p.Mask)),
		Seconds: math.Round(time.Since(start).Seconds()*10) / 10,
		HostKey: hostKey,
	}
	if err != nil {
		result.Error = maskValues(err.Error(), p.Mask)
	}
	return result
}

// execSSH signs in to the node and runs the commands, each output after a line "# command".
func (l *Labs) execSSH(ctx context.Context, p execPayload, n execNode, timeout time.Duration) (string, string, error) {
	if l.SSH == nil {
		return "", "", errors.New("SSH to the nodes is not available on this daemon")
	}
	connect := min(timeout, terminal.DefaultConnectTimeout)
	spec := terminal.Spec{
		Method: terminal.MethodSSH, Lab: p.Lab, Node: n.Node, Kind: n.Kind, Container: n.Container,
		ContainerID: n.ContainerID, Address: n.Address, Port: n.Port, Username: n.Username,
		Password: n.Password, KnownHostKey: n.KnownHostKey, ConnectSeconds: int(connect / time.Second),
	}
	run, err := l.SSH.RunCommands(ctx, spec, p.Commands)
	var b strings.Builder
	for i, output := range run.Outputs {
		b.WriteString("# " + p.Commands[i] + "\n")
		output = strings.ReplaceAll(output, "\r\n", "\n")
		b.WriteString(output)
		if output != "" && !strings.HasSuffix(output, "\n") {
			b.WriteString("\n")
		}
	}
	return b.String(), run.HostKey, err
}

// execInContainer runs the commands in one sh -c in the container of an app node, stderr
// with stdout; a non-zero exit status fails the node, its output kept.
func (l *Labs) execInContainer(ctx context.Context, p execPayload, n execNode) (string, error) {
	target := n.ContainerID
	if target == "" {
		target = n.Container
	}
	script := "exec 2>&1\n" + strings.Join(p.Commands, "\n")
	res, err := l.Docker.ExecRun(ctx, target, []string{"sh", "-c", script})
	// The output shown is cut far below the limit of ExecRun (cutOutput): a cut there is no
	// failure here.
	if err != nil && !errors.Is(err, docker.ErrExecOutputCut) {
		return "", fmt.Errorf("cannot run the commands in %s: %w", n.Node, err)
	}
	output := res.Stdout + res.Stderr
	if res.ExitCode != 0 {
		return output, fmt.Errorf("exit status %d", res.ExitCode)
	}
	return output, nil
}

// cutOutput keeps at most maxExecOutput bytes of output: its start, then execCutLine.
func cutOutput(output string) string {
	if len(output) <= maxExecOutput {
		return output
	}
	keep := maxExecOutput - len(execCutLine) - 1
	for keep > 0 && !utf8.RuneStart(output[keep]) {
		keep--
	}
	output = output[:keep]
	if !strings.HasSuffix(output, "\n") {
		output += "\n"
	}
	return output + execCutLine
}
