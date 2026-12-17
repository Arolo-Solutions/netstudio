package jobs

import (
	"context"
	"encoding/base64"
	"fmt"
	"os"
	"path/filepath"
	"time"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/clab"
	"netstudio/daemon/internal/configs"
	"netstudio/daemon/internal/labfs"
)

// configPayload is the payload of config.save: the lab, the nodes to extract (NetStudio
// sends the nodes whose template extracts configurations) and the login of each node that has
// one in NetStudio. The login wins over the credentials of the topology file on the host: it
// may have changed while the lab runs.
type configPayload struct {
	Lab         string                 `json:"lab"`
	Nodes       []string               `json:"nodes"`
	Credentials map[string]configLogin `json:"credentials,omitempty"`
}

// configLogin is the login of one node in the config.save payload.
type configLogin struct {
	Username string `json:"username"`
	Password string `json:"password,omitempty"`
}

// ConfigsResult is the result of config.save: one entry per node of the payload,
// in its order (apps/operations/config_results.py reads it).
type ConfigsResult struct {
	Nodes []SavedConfig `json:"nodes"`
}

// SavedConfig is the saved configuration of one node, in base64, or the reason it has none.
type SavedConfig struct {
	Name    string `json:"name"`
	Content string `json:"content,omitempty"`
	Error   string `json:"error,omitempty"`
}

// saveConfigs runs config.save: containerlab's save action node by node,
// then the saved file of each node read back from the lab directory (daemon/internal/configs).
// A node that fails (not in the topology, kind without extraction, not running, save or read
// error) gets its error in the result and does not fail the others; the job fails only when
// the lab is not on the host or containerlab cannot load it.
func (l *Labs) saveConfigs(ctx context.Context, job api.Job, out Output) (any, error) {
	var p configPayload
	if err := decode(job, &p, &p.Lab); err != nil {
		return nil, err
	}
	seen := map[string]bool{}
	for _, n := range p.Nodes {
		if n == "" || seen[n] {
			return nil, fmt.Errorf("%w: node %q is empty or listed twice", ErrInvalidPayload, n)
		}
		seen[n] = true
	}
	unlock, err := l.lock(ctx, p.Lab, out)
	if err != nil {
		return nil, err
	}
	defer unlock()
	t, err := l.readTopology(p.Lab)
	if err != nil {
		return nil, err
	}
	states, err := l.nodeStates(ctx, p.Lab, t)
	if err != nil {
		return nil, err
	}
	state := map[string]string{}
	container := map[string]string{}
	for _, s := range states {
		state[s.Name] = s.State
		container[s.Name] = s.ContainerID
	}

	start := time.Now()
	out.Progress(10, "saving configurations")
	result := make([]SavedConfig, len(p.Nodes))
	kinds := map[string]configs.Kind{}
	var toSave []string
	execs := map[string]bool{}
	for i, name := range p.Nodes {
		result[i].Name = name
		spec, ok := t.Topology.Nodes[name]
		if !ok {
			result[i].Error = fmt.Sprintf("lab %s has no node %s", p.Lab, name)
			continue
		}
		kind := spec.Kind
		if kind == "" {
			kind = t.Topology.Defaults.Kind
		}
		k := configs.Lookup(kind)
		kinds[name] = k
		switch {
		case !k.Extracts:
			result[i].Error = k.Reason
		case state[name] != "running":
			result[i].Error = fmt.Sprintf("the node is %s: a configuration is saved only from a running node", state[name])
		case len(k.Exec) > 0:
			execs[name] = true
		default:
			toSave = append(toSave, name)
		}
	}

	saved := map[string]clab.Saved{}
	if len(toSave) > 0 {
		out.Log("saving the configuration of %d node(s) of lab %s", len(toSave), p.Lab)
		list, err := l.Clab.SaveConfigs(ctx, l.topoPath(p.Lab), toSave, saveLogins(p.Credentials, toSave))
		if err != nil {
			return nil, fmt.Errorf("containerlab could not load lab %s to save its configurations: %w", p.Lab, err)
		}
		for _, s := range list {
			saved[s.Node] = s
		}
	}
	failed := 0
	for i := range result {
		r := &result[i]
		if execs[r.Name] {
			data, err := l.execConfig(ctx, p.Lab, r.Name, kinds[r.Name], container[r.Name])
			if err == nil {
				r.Content = base64.StdEncoding.EncodeToString(data)
				out.Log("  %-16s read, %d bytes", r.Name, len(data))
				continue
			}
			r.Error = err.Error()
		} else if s, ok := saved[r.Name]; ok {
			data, err := readSaved(l.labDir(p.Lab), kinds[r.Name], s)
			if err != nil {
				r.Error = err.Error()
			} else {
				r.Content = base64.StdEncoding.EncodeToString(data)
				out.Log("  %-16s saved, %d bytes", r.Name, len(data))
				continue
			}
		} else if r.Error == "" {
			r.Error = "containerlab did not report this node"
		}
		failed++
		out.Log("  %-16s not saved: %s", r.Name, r.Error)
	}
	out.Log("configurations of lab %s: %d saved, %d failed, in %s", p.Lab, len(result)-failed, failed,
		time.Since(start).Round(100*time.Millisecond))
	out.Progress(100, "saved")
	return ConfigsResult{Nodes: result}, nil
}

// saveLogins returns the logins of the nodes to save that have one in the payload (nil when
// none): a login without username is ignored, the file's credentials stay.
func saveLogins(given map[string]configLogin, nodes []string) map[string]clab.Login {
	var out map[string]clab.Login
	for _, name := range nodes {
		login, ok := given[name]
		if !ok || login.Username == "" {
			continue
		}
		if out == nil {
			out = map[string]clab.Login{}
		}
		out[name] = clab.Login{Username: login.Username, Password: login.Password}
	}
	return out
}

// execConfig runs the Exec command of kind k in the container of node and returns the
// configuration it printed (configs.Kind.Clean). When the kind has a Write file, the output
// is also written there, in the node folder, as containerlab's save would have.
func (l *Labs) execConfig(ctx context.Context, lab, node string, k configs.Kind, container string) ([]byte, error) {
	res, err := l.Docker.ExecRunAs(ctx, container, k.User, k.Exec)
	if err != nil {
		return nil, fmt.Errorf("the configuration could not be read in the node: %w", err)
	}
	if res.ExitCode != 0 {
		return nil, fmt.Errorf("reading the configuration exited with %d: %s", res.ExitCode, firstLines(res.Stderr, res.Stdout))
	}
	data, err := k.Clean([]byte(res.Stdout))
	if err != nil || k.Write == "" {
		return data, err
	}
	// The node folder is mounted read-write in the node: labfs neither follows a link planted
	// on the way nor writes into a FIFO, it replaces the entry.
	root, err := os.OpenRoot(l.labDir(lab))
	if err != nil {
		return nil, fmt.Errorf("open the lab folder: %w", err)
	}
	defer root.Close()
	name := filepath.Join("clab-"+lab, node, filepath.FromSlash(k.Write))
	if err := labfs.WriteFile(root, name, []byte(res.Stdout), 0o644); err != nil {
		return nil, fmt.Errorf("the configuration was read but %s could not be written: %w", k.Write, err)
	}
	return data, nil
}

// readSaved returns the saved configuration of one node, read only inside labDir (the lab
// folder): the node folder is writable from inside the node.
func readSaved(labDir string, k configs.Kind, s clab.Saved) ([]byte, error) {
	if s.Err != nil {
		return nil, fmt.Errorf("containerlab could not save the configuration: %v", s.Err)
	}
	path, err := k.Path(s.LabDir, s.Path)
	if err != nil {
		return nil, err
	}
	return configs.Read(labDir, path)
}
