package jobs

import (
	"context"
	"encoding/json"
	"os"
	"testing"
	"time"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/docker"
)

// TestProvisionRealTool runs a payload file against a real tool in a real Docker, to check a
// shipped sequence. It is skipped unless NS_PROVISION_PAYLOAD names the file (the payload as
// the daemon gets it); NS_PROVISION_OUT, when set, receives the result. Use a throwaway tool
// container, never a lab host.
func TestProvisionRealTool(t *testing.T) {
	path := os.Getenv("NS_PROVISION_PAYLOAD")
	if path == "" {
		t.Skip("NS_PROVISION_PAYLOAD not set")
	}
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	socket := os.Getenv("DOCKER_SOCKET")
	if socket == "" {
		socket = "/var/run/docker.sock"
	}
	p := NewProvisioner(docker.NewSocket(socket))
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Minute)
	defer cancel()
	out := &testOutput{}
	result, runErr := p.Run(ctx, api.Job{ID: 1, Type: ToolProvision, Payload: data}, out)
	encoded, _ := json.MarshalIndent(result, "", "  ")
	t.Logf("result:\n%s", encoded)
	if file := os.Getenv("NS_PROVISION_OUT"); file != "" {
		_ = os.WriteFile(file, encoded, 0o600)
	}
	if runErr != nil {
		t.Fatalf("provisioning failed: %v", runErr)
	}
}
