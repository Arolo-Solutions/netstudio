package terminal

import (
	"context"
	"errors"
	"fmt"
	"net"
	"strconv"

	ssh_client "github.com/Arolo-Solutions/ssh-client"
	ssh_netos "github.com/Arolo-Solutions/ssh-client/netos"
)

// CommandsRun is what RunCommands got from a node.
type CommandsRun struct {
	// Outputs holds the answer of each command run, in order: what the node printed between
	// the echo of the command and its next prompt. A command that failed has what came of
	// its answer; the commands after it have none.
	Outputs []string
	// HostKey is the SHA256 fingerprint the node presented, "" when the key exchange did
	// not happen.
	HostKey string
	// Target names where the commands ran, for the log: "admin@172.20.20.3:22".
	Target string
}

// RunCommands signs in to the node of spec over SSH as Open does (the address read from the
// container when the spec has none, the password then keyboard-interactive with the same
// answer, any host key accepted and reported), and runs commands in order with ssh-client
// and the driver of the node kind: a PTY of 512 columns, paging turned off by the driver.
// An IOS-like CLI is sent "enable" (its password question answered with the node password)
// before the commands, as the terminal does for a ">" prompt. The connection, the sign-in
// and the shell setup are bounded by the connect timeout of the spec, everything by ctx.
func (s SSH) RunCommands(ctx context.Context, spec Spec, commands []string) (CommandsRun, error) {
	return s.RunAnswering(ctx, spec, commands, nil)
}

// Answer is the reply to a question a command asks (a provisioning cli step): when the text
// the node printed since the echo of the command, or since the last reply, holds Prompt, Send
// is typed with a newline. A question asked again is answered again.
type Answer struct {
	Prompt string
	Send   string
}

// RunAnswering is RunCommands with answers to the questions the commands ask ("Do you want
// to continue? (y/n)"). Prompt is matched as a literal text contained in the end of what
// the node printed, as a terminal shows it (ssh-client Contains): a box may print spaces or
// a colour after its question, and the trailing spaces of a prompt typed in a form are
// easy to get wrong, which a suffix match would not forgive.
func (s SSH) RunAnswering(ctx context.Context, spec Spec, commands []string, answers []Answer) (CommandsRun, error) {
	var inputs []ssh_client.InputReply
	for _, a := range answers {
		inputs = append(inputs, ssh_client.InputReply{Prompt: a.Prompt, Answer: a.Send, Match: ssh_client.Contains})
	}
	address := spec.Address
	if address == "" {
		if s.Containers == nil {
			return CommandsRun{}, fmt.Errorf("%w: no management address for %s", ErrInvalid, spec.Node)
		}
		found, err := s.Containers.ContainerAddress(ctx, spec.Container)
		if err != nil {
			return CommandsRun{}, fmt.Errorf("no management address for %s: %w", spec.Node, err)
		}
		address = found
	}
	port := spec.Port
	if port == 0 {
		port = 22
	}
	hostPort := net.JoinHostPort(address, strconv.Itoa(port))
	timeout := spec.ConnectTimeout()
	driver, key := Driver(spec.Kind)
	if key == "" {
		driver = genericCLI{driver}
	}
	client, err := ssh_client.NewSshClient(hostPort, key, spec.Username, spec.Password,
		&ssh_client.SshOptions{Timeout: timeout, Netos: driver})
	if err != nil {
		return CommandsRun{}, fmt.Errorf("SSH to %s (%s): %w", spec.Node, hostPort, err)
	}
	defer client.Close()
	run := CommandsRun{Target: spec.Username + "@" + hostPort}

	connectCtx, cancel := context.WithTimeout(ctx, timeout)
	err = client.ConnectContext(connectCtx)
	cancel()
	run.HostKey = client.HostKeyFingerprint()
	if err != nil {
		if errors.Is(ctx.Err(), context.Canceled) {
			return run, fmt.Errorf("the job was cancelled before %s answered", spec.Node)
		}
		return run, connectError(spec, hostPort, timeout, err)
	}
	if enableKinds[key] {
		// At a "#" prompt "enable" changes nothing; at ">" it gives the privileged one. Its
		// answer is not part of the output.
		if _, _, err := client.RunContext(ctx, "enable", ssh_client.CommandOptions{Inputs: []ssh_client.InputReply{
			{Prompt: "assword:", Answer: spec.Password, Match: ssh_client.Suffix},
		}}); err != nil {
			return run, fmt.Errorf("signed in to %s, but enable failed: %w", spec.Node, err)
		}
	}
	for _, command := range commands {
		output, _, err := client.RunContext(ctx, command, ssh_client.CommandOptions{Body: true, DataAnswer: true, Inputs: inputs})
		run.Outputs = append(run.Outputs, output)
		if err != nil {
			return run, fmt.Errorf("%q on %s: %w", command, spec.Node, err)
		}
	}
	return run, nil
}

// genericCLI is the generic driver of ssh-client that also knows the spaced prompt of the
// kinds without a driver (FortiOS "FGT-VM # "), as the terminal login does.
type genericCLI struct {
	ssh_netos.Netos
}

func (g genericCLI) MatchPrompt(content string) bool {
	return g.Netos.MatchPrompt(content) || spacedPrompt.MatchString(content)
}
