package terminal

import (
	"context"
	"strings"
	"testing"
	"time"
)

func commandsSpec(node *fakeNode, kind, password string) Spec {
	host, port := node.address()
	return Spec{Method: MethodSSH, Lab: "dc", Node: "r1", Kind: kind, Address: host, Port: port,
		Username: node.user, Password: password, ConnectSeconds: 5}
}

// The commands of node.exec run with ssh-client on the fake node: enable for an IOS-like CLI
// signed in at ">", then each command, its answer without echo and prompt.
func TestRunCommandsEnableAndAnswers(t *testing.T) {
	node := newFakeNode(t, "admin", "admin", "c8k", ">")
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	run, err := SSH{}.RunCommands(ctx, commandsSpec(node, "cisco_c8000v", "admin"), []string{"show version", "show ip"})
	if err != nil {
		t.Fatal(err)
	}
	if len(run.Outputs) != 2 || strings.TrimSpace(run.Outputs[0]) != "out:version" || strings.TrimSpace(run.Outputs[1]) != "out:ip" {
		t.Errorf("outputs %q", run.Outputs)
	}
	if run.HostKey != node.fingerprint || !strings.HasPrefix(run.Target, "admin@127.0.0.1:") {
		t.Errorf("run %+v", run)
	}
	if typed := node.typedText(); !strings.Contains(typed, "enable\nadmin\n") || !strings.Contains(typed, "terminal length 0\n") {
		t.Errorf("typed %q", typed)
	}
}

// A kind without a driver signs in at the spaced prompt of FortiOS, and nothing is sent
// before the commands.
func TestRunCommandsSpacedPrompt(t *testing.T) {
	node := newFakeNode(t, "admin", "admin", "FGT", " #")
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	run, err := SSH{}.RunCommands(ctx, commandsSpec(node, "fortinet_fortigate", "admin"), []string{"show system"})
	if err != nil {
		t.Fatal(err)
	}
	if len(run.Outputs) != 1 || strings.TrimSpace(run.Outputs[0]) != "out:system" {
		t.Errorf("outputs %q", run.Outputs)
	}
	if typed := node.typedText(); strings.Contains(typed, "enable") {
		t.Errorf("typed %q", typed)
	}
}

func TestRunCommandsErrors(t *testing.T) {
	node := newFakeNode(t, "admin", "admin", "r1", "#")
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	run, err := SSH{}.RunCommands(ctx, commandsSpec(node, "nokia_srlinux", "wrong"), []string{"show version"})
	if err == nil || !strings.Contains(err.Error(), `refused the login "admin"`) || strings.Contains(err.Error(), "wrong") {
		t.Errorf("bad password: %v", err)
	}
	if run.HostKey != node.fingerprint || len(run.Outputs) != 0 {
		t.Errorf("run %+v", run)
	}
	spec := commandsSpec(node, "", "admin")
	spec.Address = ""
	if _, err := (SSH{}).RunCommands(ctx, spec, []string{"x"}); err == nil || !strings.Contains(err.Error(), "no management address") {
		t.Errorf("no address: %v", err)
	}
	spec.Container = "clab-dc-r1"
	host, _ := node.address()
	ssh := SSH{Containers: addressOf{host}}
	spec.Port = commandsSpec(node, "", "").Port
	if run, err := ssh.RunCommands(ctx, spec, []string{"show x"}); err != nil || strings.TrimSpace(run.Outputs[0]) != "out:x" {
		t.Errorf("address from the container: %+v %v", run, err)
	}
}

type addressOf struct{ address string }

func (a addressOf) ContainerAddress(context.Context, string) (string, error) { return a.address, nil }

// RunAnswering answers each question a command asks with the text given for it, as many
// times as it is asked (a literal text found in what the node printed since the last reply).
func TestRunAnsweringAnswersEachQuestion(t *testing.T) {
	node := newFakeNode(t, "admin", "admin", "FGT", " #")
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	run, err := SSH{}.RunAnswering(ctx, commandsSpec(node, "fortinet_fortigate", "admin"),
		[]string{"ask 2", "show system"}, []Answer{{Prompt: "Continue? (y/n)", Send: "y"}})
	if err != nil {
		t.Fatal(err)
	}
	if len(run.Outputs) != 2 || !strings.Contains(run.Outputs[0], "answers:y,y") || strings.TrimSpace(run.Outputs[1]) != "out:system" {
		t.Errorf("outputs %q", run.Outputs)
	}
}

// FortiOS adds the config block to its prompt ("FGVM (api-user) # "): a cli step that enters
// one must still see the end of each command (live: it waited 120 s on "config system api-user").
func TestSpacedPromptKnowsFortiOSConfigBlocks(t *testing.T) {
	for _, text := range []string{
		"FGVM # ",
		"out\r\nFGVM (api-user) # ",
		"FGVM01TM24000000 (maestro-api) # ",
		"FGVM (global) (system) # ",
		"FGVM (api-user) #",
	} {
		if !spacedPrompt.MatchString(text) {
			t.Errorf("%q is a FortiOS prompt", text)
		}
	}
	for _, text := range []string{
		"New API key: abc (shown once) and more",
		"FGVM (api-user) # set accprofile",
		"Please enter current administrator password:",
	} {
		if spacedPrompt.MatchString(text) {
			t.Errorf("%q is not a prompt", text)
		}
	}
}
