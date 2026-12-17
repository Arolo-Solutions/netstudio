package jobs

import (
	"bytes"
	"context"
	"crypto/tls"
	"encoding/base64"
	"encoding/json"
	"encoding/xml"
	"errors"
	"fmt"
	"io"
	"mime/multipart"
	"net/http"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/docker"
	"netstudio/daemon/internal/terminal"
)

// ToolProvision is the job type that prepares a tool of a lab (lab tools, brique 2): a
// sequence of steps NetStudio built from the stack, run here because the daemon sees the
// management network of the lab. Four kinds of step: wait for a container to be healthy, run
// a command in a container, call the REST API of the tool, and repeat steps for each router
// of the lab. NetStudio resolves ${node:...}, ${secret:...}, ${instance} and ${lab}; the
// daemon resolves ${capture:name} (a value kept by an earlier step), ${router:key} (a field
// of the router of the current loop), ${file:name} (the text of a pack file) and
// ${filejson:name} (the same as a JSON string, quotes included), as only it knows them.
//
// Node phases (firewall provisioning by packs) run before the steps: one per node of the lab
// whose template has a section in a pack, each with its own base URL, SSH login and kept
// values; a cli step runs commands in the CLI of the node. A foreach over the firewalls then
// reads ${firewall:key}, the token a phase kept in this run included.
const ToolProvision = "tool.provision"

// Kinds of provisioning step.
const (
	StepWait    = "wait"
	StepExec    = "exec"
	StepHTTP    = "http"
	StepForeach = "foreach"
	// StepCLI runs commands in the CLI of the node of a phase, over SSH (node phases only).
	StepCLI = "cli"
)

// Loops of a foreach step.
const (
	EachRouters   = "routers"
	EachFirewalls = "firewalls"
)

// AuthNone as the auth of a step sends the call without the authentication header of the
// sequence: the call that makes the first token has none yet.
const AuthNone = "none"

// Defaults of the provisioning.
const (
	provisionWaitTimeout = 120 * time.Second
	provisionWaitPoll    = 2 * time.Second
	provisionHTTPTimeout = 30 * time.Second
	// provisionCLITimeout bounds a cli step without a timeout, in seconds.
	provisionCLITimeout = 120
	// Bounds of the retry of an http step, in seconds.
	minRetryEvery   = 1
	maxRetryEvery   = 300
	maxRetryTimeout = 3600
	// maxResponse bounds the part of an answer read: kept values and error text.
	maxResponse = 1 << 20
	// minMasked is the shortest kept value of an earlier run that is hidden from the log.
	minMasked = 8
	// errorBody is how much of an answer an error message shows.
	errorBody = 300
)

// ProvisionDocker is what the provisioning needs from Docker (docker.Socket implements it).
type ProvisionDocker interface {
	ExecRun(ctx context.Context, container string, cmd []string) (docker.ExecResult, error)
	ContainerList(ctx context.Context, labels map[string]string) ([]docker.Container, error)
}

// ProvisionPayload is the payload of a tool.provision job.
type ProvisionPayload struct {
	// Lab and Instance name what is provisioned, for the log.
	Lab      string `json:"lab"`
	Instance string `json:"instance"`
	// BaseURL is the address of the tool on the management network, without a trailing slash.
	BaseURL string `json:"base_url"`
	// Auth is the value of the authentication header of every call (a step may replace it),
	// for instance "Bearer ${capture:token}"; AuthHeader is its name (Authorization).
	Auth       string `json:"auth"`
	AuthHeader string `json:"auth_header"`
	// InsecureTLS accepts the self-signed certificate of a tool on the management network.
	InsecureTLS bool `json:"insecure_tls"`
	// Captured holds the values kept by an earlier run (the token of the account), read by
	// ${capture:name} and by skip_if_kept.
	Captured map[string]string `json:"captured"`
	// Mask lists values that never appear in the log (passwords the steps carry).
	Mask []string `json:"mask"`
	// Files are the files of the pack the steps send, by name, base64 encoded.
	Files map[string]string `json:"files"`
	// Routers are the routers of the lab, one map of fields each (name, mgmt_ip, ...).
	Routers []map[string]string `json:"routers"`
	Steps   []ProvisionStep     `json:"steps"`
	// Nodes are the node phases, run in order before Steps.
	Nodes []ProvisionNode `json:"nodes"`
	// Firewalls are the firewalls of the lab (name, mgmt_ip, kind, vendor, netos, scope,
	// token), read by ${firewall:key} in a foreach over them.
	Firewalls []map[string]string `json:"firewalls"`
}

// ProvisionNode is the phase of one node: the steps of the section of its template, run with
// its own base URL (its REST API), its SSH login (cli steps) and its kept values, which start
// from Captured (kept by earlier runs). Its password is never logged.
type ProvisionNode struct {
	Name        string            `json:"name"`
	Kind        string            `json:"kind"`
	Address     string            `json:"address"`
	Username    string            `json:"username"`
	Password    string            `json:"password"`
	BaseURL     string            `json:"base_url"`
	InsecureTLS bool              `json:"insecure_tls"`
	Captured    map[string]string `json:"captured"`
	Steps       []ProvisionStep   `json:"steps"`
	// Container is the Docker name of the node: the phase first waits up to ReadyTimeout
	// seconds (default 1200) for it to run and be healthy (a vrnetlab VM is healthy once
	// booted: before that its SSH and API do not answer). "" runs the steps at once.
	Container    string `json:"container,omitempty"`
	ReadyTimeout int    `json:"ready_timeout,omitempty"`
}

// nodeReadyTimeout is how long a node phase waits for its node by default (a PA-VM boots in
// about 10 minutes).
const nodeReadyTimeout = 1200

// ProvisionStep is one step of a sequence.
type ProvisionStep struct {
	Type string `json:"type"`
	// Name labels the step in the log.
	Name string `json:"name,omitempty"`

	// wait: Container is the name of the container, Timeout the seconds to wait for it.
	Container string `json:"container,omitempty"`
	Timeout   int    `json:"timeout,omitempty"`

	// exec: Cmd runs in Container; a failing command stops the sequence unless AllowFailure.
	// http: a call that fails (a status that is not accepted, an answer without the value to
	// keep) does not stop the sequence either when AllowFailure is set; nothing is kept then.
	Cmd          []string `json:"cmd,omitempty"`
	AllowFailure bool     `json:"allow_failure,omitempty"`

	// http: the call. Body is sent as text (JSON by default); File sends a file of the pack,
	// as a multipart form field when Field is set. Accept lists the statuses that are not an
	// error (2xx by default; 409 for "already there").
	Method      string          `json:"method,omitempty"`
	Path        string          `json:"path,omitempty"`
	Body        string          `json:"body,omitempty"`
	File        string          `json:"file,omitempty"`
	Field       string          `json:"field,omitempty"`
	ContentType string          `json:"content_type,omitempty"`
	Auth        string          `json:"auth,omitempty"` // "none": no header on this call
	Basic       *ProvisionBasic `json:"basic,omitempty"`
	Accept      []int           `json:"accept,omitempty"`

	// Keep stores values of the answer (or of the output of a command) for later steps.
	Keep []ProvisionKeep `json:"keep,omitempty"`
	// SkipIfKept skips the step when the value of that name is already kept.
	SkipIfKept string `json:"skip_if_kept,omitempty"`

	// SkipIfEmpty skips the step when it is "" (NetStudio resolved it: "${node:license}");
	// nil, the key absent, is no condition.
	SkipIfEmpty *string `json:"skip_if_empty,omitempty"`

	// foreach: Each is "routers" or "firewalls"; Steps run once per item, each with its own
	// kept values.
	Each  string          `json:"each,omitempty"`
	Steps []ProvisionStep `json:"steps,omitempty"`

	// cli (node phases only): Commands run in order in the CLI of the node, the questions
	// they ask answered by Answers; Timeout bounds the whole step (default 120 s).
	Commands []string          `json:"commands,omitempty"`
	Answers  []ProvisionAnswer `json:"answers,omitempty"`

	// http: Retry repeats a call that fails (a transport error, a status neither 2xx nor
	// accepted) every Every seconds until Timeout seconds.
	Retry *ProvisionRetry `json:"retry,omitempty"`
}

// ProvisionAnswer answers a question of a cli step: when the node prints Prompt (a literal
// text), Send is typed with a newline, as many times as it is asked.
type ProvisionAnswer struct {
	Prompt string `json:"prompt"`
	Send   string `json:"send"`
}

// ProvisionRetry is the retry of an http step, in seconds: 1 <= Every <= 300,
// Every <= Timeout <= 3600.
type ProvisionRetry struct {
	Every   int `json:"every"`
	Timeout int `json:"timeout"`
}

// ProvisionBasic is a basic authentication for one step (NetBox gives its token that way).
type ProvisionBasic struct {
	User     string `json:"user"`
	Password string `json:"password"`
}

// ProvisionKeep stores one value: From is "stdout" or "stderr" of a command (its last non-empty
// line: a tool may log before the value), a path of the JSON answer of a call ("$.id",
// "$.data[0].key"), "regex:<re>" (group 1, or the whole match without a group, of the first
// match in the output: all the outputs of a cli step, stdout of an exec, the body of an
// answer) or "xpath:/a/b" (the trimmed text of the first element at that path of an XML
// answer). Secret keeps it out of the log.
type ProvisionKeep struct {
	Name   string `json:"name"`
	From   string `json:"from"`
	Secret bool   `json:"secret,omitempty"`
}

// ProvisionResult is the result of a tool.provision job. Captured are the values kept at the
// top level (not in a loop): NetStudio stores them, sealed, for the next run.
type ProvisionResult struct {
	Steps    []ProvisionStepResult `json:"steps"`
	Captured map[string]string     `json:"captured"`
	// Nodes says what became of each node phase, with the values it kept (those of earlier
	// runs included): NetStudio stores them, sealed, on the node.
	Nodes []ProvisionNodeResult `json:"nodes"`
}

// ProvisionNodeResult is the end of a node phase: ok (every step ok or skipped) or failed.
type ProvisionNodeResult struct {
	Name     string            `json:"name"`
	Status   string            `json:"status"`
	Captured map[string]string `json:"captured"`
}

// ProvisionStepResult says what became of one step ("4.1" is the first step of the loop).
type ProvisionStepResult struct {
	Index  string `json:"index"`
	Name   string `json:"name"`
	Status string `json:"status"` // ok, skipped, failed
	Detail string `json:"detail,omitempty"`
	// Item is the router or the firewall a step of a loop ran for, the node of a node phase
	// (empty for a stack step outside a loop).
	Item string `json:"item,omitempty"`
}

// ProvisionSSH runs the commands of a cli step on a node (terminal.SSH implements it).
type ProvisionSSH interface {
	RunAnswering(ctx context.Context, spec terminal.Spec, commands []string, answers []terminal.Answer) (terminal.CommandsRun, error)
}

// Provisioner runs tool.provision jobs.
type Provisioner struct {
	Docker ProvisionDocker
	// SSH runs the cli steps; nil fails them.
	SSH ProvisionSSH
	// PollEvery spaces the health checks of a wait step (default 2 s); tests shorten it.
	PollEvery time.Duration
	// Second is the unit of the retry of an http step and of the timeout of a cli step
	// (default time.Second); tests shorten it.
	Second time.Duration
}

// NewProvisioner returns a provisioner over docker.
func NewProvisioner(d ProvisionDocker) *Provisioner {
	return &Provisioner{Docker: d, PollEvery: provisionWaitPoll, Second: time.Second}
}

// Register sets the handler of tool.provision on d.
func (p *Provisioner) Register(d *Dispatcher) {
	d.Register(ToolProvision, p.Run)
}

// run is the state of one job.
type provisionRun struct {
	p       *Provisioner
	payload ProvisionPayload
	out     Output
	files   map[string][]byte
	masks   []string
	results []ProvisionStepResult
	top     map[string]string
	nodes   []ProvisionNodeResult
	// phaseKept holds the values each node phase kept, by node name: the firewalls loop
	// reads its token there.
	phaseKept map[string]map[string]string
}

// provisionTarget is what the steps of a sequence call: the tool of the stack, or the node of
// a phase (its REST API, and its CLI for a cli step).
type provisionTarget struct {
	baseURL    string
	auth       string
	authHeader string
	client     *http.Client
	node       *ProvisionNode
}

// scope holds what ${capture:...}, ${router:...} and ${firewall:...} read: the kept values of
// the level, then those of the level above, and the item of the loop. The top scope of a
// sequence holds its target, and for a node phase the prefix of its result indexes and its
// node name as item.
type scope struct {
	kept   map[string]string
	parent *scope
	// loop is the router or the firewall of a foreach, each says which.
	loop   map[string]string
	each   string
	item   string
	target *provisionTarget
	prefix string
}

func (s *scope) get(name string) (string, bool) {
	for c := s; c != nil; c = c.parent {
		if v, ok := c.kept[name]; ok && v != "" {
			return v, true
		}
	}
	return "", false
}

// loopField reads a field of the item of the closest loop, when it is a loop over each.
func (s *scope) loopField(each, key string) (string, bool) {
	for c := s; c != nil; c = c.parent {
		if c.loop != nil {
			if c.each != each {
				return "", false
			}
			v, ok := c.loop[key]
			return v, ok
		}
	}
	return "", false
}

// itemName is the router or firewall of the loop, else the node of the phase, else "".
func (s *scope) itemName() string {
	for c := s; c != nil; c = c.parent {
		if c.item != "" {
			return c.item
		}
	}
	return ""
}

// indexPrefix is the prefix of the result indexes ("fw-fgt." in a node phase).
func (s *scope) indexPrefix() string {
	for c := s; c != nil; c = c.parent {
		if c.prefix != "" {
			return c.prefix
		}
	}
	return ""
}

func (s *scope) targetOf() *provisionTarget {
	for c := s; c != nil; c = c.parent {
		if c.target != nil {
			return c.target
		}
	}
	return &provisionTarget{}
}

var placeholder = regexp.MustCompile(`\$\{([^}]*)\}`)

// Run is the handler of tool.provision: it runs the steps in order and stops at the first one
// that fails. The result, with the values kept so far, goes with the error.
func (p *Provisioner) Run(ctx context.Context, job api.Job, out Output) (any, error) {
	var payload ProvisionPayload
	if err := json.Unmarshal(job.Payload, &payload); err != nil {
		return nil, fmt.Errorf("%w: %v", ErrInvalidPayload, err)
	}
	if len(payload.Steps) == 0 && len(payload.Nodes) == 0 {
		return nil, fmt.Errorf("%w: the sequence has no step", ErrInvalidPayload)
	}
	run := &provisionRun{p: p, payload: payload, out: out, top: map[string]string{}, phaseKept: map[string]map[string]string{}}
	for name, value := range payload.Captured {
		run.top[name] = value
	}
	run.masks = append(run.masks, payload.Mask...)
	captured := []map[string]string{payload.Captured}
	for _, node := range payload.Nodes {
		run.masks = append(run.masks, node.Password)
		captured = append(captured, node.Captured)
	}
	for _, values := range captured {
		for _, value := range values {
			if len(value) >= minMasked { // a short value (an id) would hide itself everywhere
				run.masks = append(run.masks, value)
			}
		}
	}
	run.files = map[string][]byte{}
	for name, content := range payload.Files {
		data, err := base64.StdEncoding.DecodeString(content)
		if err != nil {
			return nil, fmt.Errorf("%w: file %q is not base64", ErrInvalidPayload, name)
		}
		run.files[name] = data
	}
	if err := run.validatePayload(); err != nil {
		return nil, err
	}
	client, transport := provisionClient(payload.InsecureTLS)
	defer transport.CloseIdleConnections()

	top := &scope{kept: run.top, target: &provisionTarget{
		baseURL: payload.BaseURL, auth: payload.Auth, authHeader: payload.AuthHeader, client: client,
	}}
	out.Log("provisioning %s in lab %s: %d node phases, %d steps", payload.Instance, payload.Lab, len(payload.Nodes), len(payload.Steps))
	result := func() ProvisionResult {
		return ProvisionResult{Steps: run.results, Captured: copyMap(run.top), Nodes: append([]ProvisionNodeResult{}, run.nodes...)}
	}
	// A phase that fails is recorded and the next ones run, then the stack steps: the job
	// ends failed with the first error.
	var first error
	for _, node := range payload.Nodes {
		if err := run.phase(ctx, node); err != nil {
			if ctx.Err() != nil {
				return result(), ctx.Err()
			}
			if first == nil {
				first = err
			}
		}
	}
	if len(payload.Steps) > 0 {
		if err := run.steps(ctx, payload.Steps, top, ""); err != nil {
			if ctx.Err() != nil {
				return result(), ctx.Err()
			}
			if first == nil {
				first = err
			}
		}
	}
	if first != nil {
		return result(), first
	}
	out.Progress(100, "provisioned")
	return result(), nil
}

// provisionClient returns the HTTP client of a sequence and its transport, to close.
func provisionClient(insecure bool) (*http.Client, *http.Transport) {
	transport := &http.Transport{TLSClientConfig: &tls.Config{InsecureSkipVerify: insecure}} //nolint:gosec // a tool on the management network has a self-signed certificate; the flag is the administrator's choice
	return &http.Client{Timeout: provisionHTTPTimeout, Transport: transport}, transport
}

// phase runs the steps of one node with its own target and kept values, and records its end.
func (r *provisionRun) phase(ctx context.Context, node ProvisionNode) error {
	client, transport := provisionClient(node.InsecureTLS)
	defer transport.CloseIdleConnections()
	kept := copyMap(node.Captured)
	sc := &scope{kept: kept, item: node.Name, prefix: node.Name + ".", target: &provisionTarget{
		baseURL: node.BaseURL, client: client, node: &node,
	}}
	r.log("node %s: %d steps", node.Name, len(node.Steps))
	err := r.nodeReady(ctx, node)
	if err == nil {
		err = r.steps(ctx, node.Steps, sc, "")
	}
	r.phaseKept[node.Name] = kept
	status := "ok"
	if err != nil {
		status = "failed"
	}
	r.nodes = append(r.nodes, ProvisionNodeResult{Name: node.Name, Status: status, Captured: copyMap(kept)})
	if err != nil {
		return fmt.Errorf("node %s: %w", node.Name, err)
	}
	return nil
}

// nodeReady waits for the container of a node phase to run and be healthy; a node that is not
// ready in time fails its phase (step "<node>.0").
func (r *provisionRun) nodeReady(ctx context.Context, node ProvisionNode) error {
	if node.Container == "" {
		return nil
	}
	timeout := node.ReadyTimeout
	if timeout <= 0 {
		timeout = nodeReadyTimeout
	}
	index, name := node.Name+".0", "wait for "+node.Name
	detail, err := r.wait(ctx, ProvisionStep{Type: StepWait, Container: node.Container, Timeout: timeout})
	if err != nil {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		message := r.hide(err.Error())
		r.log("step %s %s: failed: %s", index, name, message)
		r.results = append(r.results, ProvisionStepResult{Index: index, Name: name, Status: "failed", Detail: message, Item: node.Name})
		return fmt.Errorf("step %s (%s): %s", index, name, message)
	}
	r.log("step %s %s: ok (%s)", index, name, detail)
	r.results = append(r.results, ProvisionStepResult{Index: index, Name: name, Status: "ok", Detail: detail, Item: node.Name})
	return nil
}

func copyMap(m map[string]string) map[string]string {
	out := make(map[string]string, len(m))
	for k, v := range m {
		out[k] = v
	}
	return out
}

// validatePayload refuses a payload the daemon cannot run, before any step runs: the stack
// steps, then each node phase.
func (r *provisionRun) validatePayload() error {
	if err := r.validate(r.payload.Steps, false, false); err != nil {
		return err
	}
	seen := map[string]bool{}
	for i, node := range r.payload.Nodes {
		switch {
		case node.Name == "":
			return fmt.Errorf("%w: node %d has no name", ErrInvalidPayload, i+1)
		case seen[node.Name]:
			return fmt.Errorf("%w: node %s is given twice", ErrInvalidPayload, node.Name)
		case len(node.Steps) == 0:
			return fmt.Errorf("%w: node %s has no step", ErrInvalidPayload, node.Name)
		}
		seen[node.Name] = true
		if err := r.validate(node.Steps, false, true); err != nil {
			return fmt.Errorf("node %s: %w", node.Name, err)
		}
		if hasCLI(node.Steps) && (node.Address == "" || node.Username == "") {
			return fmt.Errorf("%w: node %s: a cli step needs the address and the username of the node", ErrInvalidPayload, node.Name)
		}
	}
	for i, firewall := range r.payload.Firewalls {
		if firewall["name"] == "" {
			return fmt.Errorf("%w: firewall %d has no name", ErrInvalidPayload, i+1)
		}
	}
	return nil
}

func hasCLI(steps []ProvisionStep) bool {
	for _, s := range steps {
		if s.Type == StepCLI || hasCLI(s.Steps) {
			return true
		}
	}
	return false
}

// validate refuses a sequence the daemon cannot run, before any step runs. inPhase: the steps
// of a node phase, where a cli step may run.
func (r *provisionRun) validate(steps []ProvisionStep, inLoop, inPhase bool) error {
	for i, s := range steps {
		where := fmt.Sprintf("step %d", i+1)
		if err := validateKeeps(s, where); err != nil {
			return err
		}
		if s.Retry != nil {
			if s.Type != StepHTTP {
				return fmt.Errorf("%w: %s: retry is only for http steps", ErrInvalidPayload, where)
			}
			if s.Retry.Every < minRetryEvery || s.Retry.Every > maxRetryEvery || s.Retry.Timeout < s.Retry.Every || s.Retry.Timeout > maxRetryTimeout {
				return fmt.Errorf("%w: %s: retry needs %d <= every <= %d and every <= timeout <= %d (seconds)",
					ErrInvalidPayload, where, minRetryEvery, maxRetryEvery, maxRetryTimeout)
			}
		}
		switch s.Type {
		case StepCLI:
			if !inPhase {
				return fmt.Errorf("%w: %s (cli) runs only in the section of a node template", ErrInvalidPayload, where)
			}
			if len(s.Commands) == 0 {
				return fmt.Errorf("%w: %s (cli) needs commands", ErrInvalidPayload, where)
			}
			for _, a := range s.Answers {
				if a.Prompt == "" {
					return fmt.Errorf("%w: %s (cli): an answer needs a prompt", ErrInvalidPayload, where)
				}
			}
		case StepWait:
			if s.Container == "" {
				return fmt.Errorf("%w: %s (wait) has no container", ErrInvalidPayload, where)
			}
		case StepExec:
			if s.Container == "" || len(s.Cmd) == 0 {
				return fmt.Errorf("%w: %s (exec) needs a container and a command", ErrInvalidPayload, where)
			}
		case StepHTTP:
			if s.Path == "" || !strings.HasPrefix(s.Path, "/") {
				return fmt.Errorf("%w: %s (http) needs a path starting with /", ErrInvalidPayload, where)
			}
			if s.File != "" {
				if _, ok := r.files[s.File]; !ok {
					return fmt.Errorf("%w: %s sends the file %q, which the pack does not have", ErrInvalidPayload, where, s.File)
				}
			}
		case StepForeach:
			if inLoop {
				return fmt.Errorf("%w: %s: a loop inside a loop is not supported", ErrInvalidPayload, where)
			}
			if (s.Each != EachRouters && s.Each != EachFirewalls) || len(s.Steps) == 0 {
				return fmt.Errorf("%w: %s (foreach) needs each=routers or each=firewalls, and steps", ErrInvalidPayload, where)
			}
			if err := r.validate(s.Steps, true, inPhase); err != nil {
				return err
			}
		default:
			return fmt.Errorf("%w: %s has the unknown type %q", ErrInvalidPayload, where, s.Type)
		}
	}
	return nil
}

// validateKeeps refuses a regex that does not compile and an xpath that is not an absolute
// path of element names, or not on an http step.
func validateKeeps(s ProvisionStep, where string) error {
	for _, k := range s.Keep {
		if re, ok := strings.CutPrefix(k.From, keepRegex); ok {
			if _, err := regexp.Compile(re); err != nil {
				return fmt.Errorf("%w: %s: keep %s: %q is not a valid regular expression: %v", ErrInvalidPayload, where, k.Name, re, err)
			}
		}
		if path, ok := strings.CutPrefix(k.From, keepXPath); ok {
			if s.Type != StepHTTP {
				return fmt.Errorf("%w: %s: keep %s: xpath reads an http answer", ErrInvalidPayload, where, k.Name)
			}
			if _, ok := xpathNames(path); !ok {
				return fmt.Errorf("%w: %s: keep %s: %q is not an absolute path of element names (/a/b)", ErrInvalidPayload, where, k.Name, path)
			}
		}
	}
	return nil
}

// log writes a line with every secret hidden.
func (r *provisionRun) log(format string, args ...any) {
	r.out.Log("%s", r.hide(fmt.Sprintf(format, args...)))
}

// hide replaces the secret values in text.
func (r *provisionRun) hide(text string) string {
	masks := append([]string(nil), r.masks...)
	sort.Slice(masks, func(i, j int) bool { return len(masks[i]) > len(masks[j]) })
	for _, secret := range masks {
		if secret != "" {
			text = strings.ReplaceAll(text, secret, "••••")
		}
	}
	return text
}

func (r *provisionRun) steps(ctx context.Context, steps []ProvisionStep, sc *scope, prefix string) error {
	for i, step := range steps {
		if err := ctx.Err(); err != nil {
			return err
		}
		index := prefix + strconv.Itoa(i+1)
		shown := sc.indexPrefix() + index
		name := step.label()
		item := sc.itemName()
		if step.SkipIfEmpty != nil && *step.SkipIfEmpty == "" {
			r.log("step %s %s: skipped, %s is empty", shown, name, name)
			r.results = append(r.results, ProvisionStepResult{Index: shown, Name: name, Status: "skipped", Detail: name + " is empty", Item: item})
			continue
		}
		if step.SkipIfKept != "" {
			if _, ok := sc.get(step.SkipIfKept); ok {
				r.log("step %s %s: skipped, %s is already kept", shown, name, step.SkipIfKept)
				r.results = append(r.results, ProvisionStepResult{Index: shown, Name: name, Status: "skipped", Item: item})
				continue
			}
		}
		detail, err := r.step(ctx, step, sc, index)
		if err != nil {
			if ctx.Err() != nil {
				return ctx.Err() // the job was cancelled or the daemon stops: the dispatcher says so
			}
			message := r.hide(err.Error())
			r.log("step %s %s: failed: %s", shown, name, message)
			if step.Type != StepForeach { // the step of the loop that failed is already recorded
				r.results = append(r.results, ProvisionStepResult{Index: shown, Name: name, Status: "failed", Detail: message, Item: item})
			}
			return fmt.Errorf("step %s (%s): %s", index, name, message)
		}
		if step.Type != StepForeach {
			r.log("step %s %s: ok%s", shown, name, suffix(detail))
			r.results = append(r.results, ProvisionStepResult{Index: shown, Name: name, Status: "ok", Detail: r.hide(detail), Item: item})
		}
	}
	return nil
}

func suffix(detail string) string {
	if detail == "" {
		return ""
	}
	return " (" + detail + ")"
}

func (s ProvisionStep) label() string {
	if s.Name != "" {
		return s.Name
	}
	switch s.Type {
	case StepWait:
		return "wait " + s.Container
	case StepExec:
		return "run " + strings.Join(s.Cmd[:min(len(s.Cmd), 3)], " ")
	case StepHTTP:
		return strings.ToUpper(orDefault(s.Method, http.MethodGet)) + " " + s.Path
	case StepCLI:
		if len(s.Commands) > 0 {
			return "cli " + s.Commands[0]
		}
	}
	return s.Type
}

func orDefault(value, fallback string) string {
	if value == "" {
		return fallback
	}
	return value
}

// step runs one step and returns a short detail for the log.
func (r *provisionRun) step(ctx context.Context, s ProvisionStep, sc *scope, index string) (string, error) {
	switch s.Type {
	case StepWait:
		return r.wait(ctx, s)
	case StepExec:
		return r.exec(ctx, s, sc)
	case StepHTTP:
		return r.http(ctx, s, sc)
	case StepCLI:
		return r.cli(ctx, s, sc)
	case StepForeach:
		items, noun := r.loopItems(s.Each)
		shown := sc.indexPrefix() + index
		for n, item := range items {
			r.log("step %s: %s %s (%d of %d)", shown, noun, item["name"], n+1, len(items))
			inner := &scope{kept: map[string]string{}, parent: sc, loop: item, each: s.Each, item: item["name"]}
			if err := r.steps(ctx, s.Steps, inner, index+"."); err != nil {
				return "", fmt.Errorf("%s %s: %w", noun, item["name"], err)
			}
		}
		r.results = append(r.results, ProvisionStepResult{
			Index: shown, Name: s.label(), Status: "ok", Detail: fmt.Sprintf("%d %ss", len(items), noun), Item: sc.itemName(),
		})
		return "", nil
	}
	return "", fmt.Errorf("unknown step type %q", s.Type)
}

// loopItems returns the items of a foreach and their noun. The firewalls are read with the
// values their node phase kept in this run (its token), and one still without a token is
// left out: its phase did not make one.
func (r *provisionRun) loopItems(each string) ([]map[string]string, string) {
	if each != EachFirewalls {
		return r.payload.Routers, "router"
	}
	var items []map[string]string
	for _, firewall := range r.payload.Firewalls {
		item := copyMap(firewall)
		for key, value := range r.phaseKept[firewall["name"]] {
			if _, field := item[key]; (field || key == "token") && key != "name" && value != "" {
				item[key] = value
			}
		}
		if item["token"] == "" {
			r.log("firewall %s: no token kept, left out", item["name"])
			continue
		}
		items = append(items, item)
	}
	return items, "firewall"
}

// resolve replaces ${capture:name}, ${router:key} and ${firewall:key}. Another placeholder is a mistake of
// NetStudio (it resolves the others before sending) and fails the step.
func (r *provisionRun) resolve(text string, sc *scope) (string, error) {
	var failed error
	out := placeholder.ReplaceAllStringFunc(text, func(match string) string {
		name := match[2 : len(match)-1]
		kind, key, _ := strings.Cut(name, ":")
		switch kind {
		case "capture":
			if v, ok := sc.get(key); ok {
				return v
			}
			failed = fmt.Errorf("${capture:%s}: no step kept %s before this one", key, key)
		case "file", "filejson":
			data, ok := r.files[key]
			if !ok {
				failed = fmt.Errorf("${%s:%s}: the pack has no file %s", kind, key, key)
				return match
			}
			if kind == "file" {
				return string(data)
			}
			encoded, _ := json.Marshal(string(data))
			return string(encoded)
		case "router":
			if v, ok := sc.loopField(EachRouters, key); ok {
				return v
			}
			failed = fmt.Errorf("${router:%s}: not inside a loop over the routers, or the router has no %s", key, key)
		case "firewall":
			if v, ok := sc.loopField(EachFirewalls, key); ok {
				return v
			}
			failed = fmt.Errorf("${firewall:%s}: not inside a loop over the firewalls, or the firewall has no %s", key, key)
		default:
			failed = fmt.Errorf("${%s} was not resolved by NetStudio", name)
		}
		return match
	})
	return out, failed
}

func (r *provisionRun) wait(ctx context.Context, s ProvisionStep) (string, error) {
	timeout := provisionWaitTimeout
	if s.Timeout > 0 {
		timeout = time.Duration(s.Timeout) * time.Second
	}
	poll := r.p.PollEvery
	if poll <= 0 {
		poll = provisionWaitPoll
	}
	deadline := time.Now().Add(timeout)
	last := "not found"
	for {
		list, err := r.p.Docker.ContainerList(ctx, nil)
		if err != nil {
			return "", fmt.Errorf("Docker does not answer: %w", err)
		}
		last = "not found"
		for _, c := range list {
			if strings.TrimPrefix(c.Name, "/") != s.Container {
				continue
			}
			last = "state " + c.State
			if c.Health != "" {
				last += ", health " + c.Health
			}
			if c.State == "running" && (c.Health == "" || c.Health == docker.HealthHealthy) {
				return last, nil
			}
		}
		if time.Now().After(deadline) {
			return "", fmt.Errorf("%s is not ready after %s (%s)", s.Container, timeout, last)
		}
		select {
		case <-ctx.Done():
			return "", ctx.Err()
		case <-time.After(poll):
		}
	}
}

func (r *provisionRun) exec(ctx context.Context, s ProvisionStep, sc *scope) (string, error) {
	cmd := make([]string, len(s.Cmd))
	for i, arg := range s.Cmd {
		resolved, err := r.resolve(arg, sc)
		if err != nil {
			return "", err
		}
		cmd[i] = resolved
	}
	result, err := r.p.Docker.ExecRun(ctx, s.Container, cmd)
	if err != nil {
		return "", fmt.Errorf("cannot run the command in %s: %w", s.Container, err)
	}
	if result.ExitCode != 0 && !s.AllowFailure {
		return "", fmt.Errorf("the command exited with %d: %s", result.ExitCode, firstLines(result.Stderr, result.Stdout))
	}
	streams := map[string]string{"stdout": strings.TrimSpace(result.Stdout), "stderr": strings.TrimSpace(result.Stderr)}
	if err := r.keep(s.Keep, sc, keepSource{kind: StepExec, streams: streams, text: result.Stdout}); err != nil {
		return "", err
	}
	if result.ExitCode != 0 {
		return fmt.Sprintf("exit %d, allowed", result.ExitCode), nil
	}
	return "", nil
}

// firstLines returns the start of the first non-empty text, for an error message.
func firstLines(texts ...string) string {
	for _, text := range texts {
		if text = strings.TrimSpace(text); text != "" {
			if len(text) > errorBody {
				text = text[:errorBody] + "..."
			}
			return text
		}
	}
	return "no output"
}

func (r *provisionRun) http(ctx context.Context, s ProvisionStep, sc *scope) (string, error) {
	t := sc.targetOf()
	path, err := r.resolve(s.Path, sc)
	if err != nil {
		return "", err
	}
	target := strings.TrimSuffix(t.baseURL, "/") + path
	method := strings.ToUpper(orDefault(s.Method, http.MethodGet))
	body, contentType, err := r.body(s, sc)
	if err != nil {
		return "", err
	}
	header := http.Header{}
	if contentType != "" {
		header.Set("Content-Type", contentType)
	}
	header.Set("Accept", "application/json")
	var basicUser, basicPassword string
	switch {
	case s.Basic != nil:
		user, err1 := r.resolve(s.Basic.User, sc)
		password, err2 := r.resolve(s.Basic.Password, sc)
		if err := errors.Join(err1, err2); err != nil {
			return "", err
		}
		basicUser, basicPassword = user, password
		r.masks = append(r.masks, password)
	case s.Auth == AuthNone:
		// The step asks for no authentication (the call that makes the token).
	default:
		auth := orDefault(s.Auth, t.auth)
		if auth != "" {
			value, err := r.resolve(auth, sc)
			if err != nil {
				return "", err
			}
			header.Set(orDefault(t.authHeader, "Authorization"), value)
		}
	}
	// A failure the step allows is told and the sequence goes on (nothing is kept).
	failed := func(err error) (string, error) {
		if s.AllowFailure && ctx.Err() == nil {
			r.log("  %s (allowed to fail: the sequence goes on)", err)
			return "failed, allowed", nil
		}
		return "", err
	}
	// call sends the request once: an error is a transport error or a status that is not
	// accepted, the one a retry repeats.
	call := func() (int, []byte, error) {
		req, err := http.NewRequestWithContext(ctx, method, target, bytes.NewReader(body))
		if err != nil {
			return 0, nil, fmt.Errorf("%s %s: %w", method, path, err)
		}
		req.Header = header.Clone()
		if s.Basic != nil {
			req.SetBasicAuth(basicUser, basicPassword)
		}
		resp, err := t.client.Do(req)
		if err != nil {
			return 0, nil, fmt.Errorf("%s %s: %w", method, path, err)
		}
		defer resp.Body.Close()
		data, err := io.ReadAll(io.LimitReader(resp.Body, maxResponse))
		if err != nil {
			return 0, nil, fmt.Errorf("%s %s: %w", method, path, err)
		}
		if !accepts(s, resp.StatusCode) {
			return resp.StatusCode, data, fmt.Errorf("%s %s answered %d: %s", method, path, resp.StatusCode, firstLines(string(data)))
		}
		return resp.StatusCode, data, nil
	}
	status, data, err := call()
	if err != nil && s.Retry != nil {
		unit := r.p.second()
		every := time.Duration(s.Retry.Every) * unit
		deadline := time.Now().Add(time.Duration(s.Retry.Timeout) * unit)
		for attempt := 1; err != nil && ctx.Err() == nil && time.Now().Before(deadline); attempt++ {
			r.log("  %s (attempt %d, again in %d s)", err, attempt, s.Retry.Every)
			select {
			case <-ctx.Done():
			case <-time.After(every):
				status, data, err = call()
			}
		}
		if ctx.Err() != nil {
			return "", ctx.Err()
		}
	}
	if err != nil {
		return failed(err)
	}
	if status < 200 || status > 299 {
		// Accepted although it is not a 2xx: say the status and the start of the answer, so that
		// "already there" can be told from a real error (the log hides the secrets).
		r.log("  %s %s answered %d, accepted by the step: %s", method, path, status, bodyStart(data))
	}
	var answer any
	if len(s.Keep) > 0 && len(bytes.TrimSpace(data)) > 0 {
		decoder := json.NewDecoder(bytes.NewReader(data))
		decoder.UseNumber()
		if err := decoder.Decode(&answer); err != nil {
			answer = nil
		}
	}
	if err := r.keep(s.Keep, sc, keepSource{kind: StepHTTP, answer: answer, text: string(data)}); err != nil {
		return failed(fmt.Errorf("%s %s answered %d: %w", method, path, status, err))
	}
	return strconv.Itoa(status), nil
}

// accepts says whether a status is not an error for the step: 2xx, or one of accept.
func accepts(s ProvisionStep, status int) bool {
	if status >= 200 && status <= 299 {
		return true
	}
	for _, code := range s.Accept {
		if code == status {
			return true
		}
	}
	return false
}

func (p *Provisioner) second() time.Duration {
	if p.Second <= 0 {
		return time.Second
	}
	return p.Second
}

// cli runs the commands of the step in the CLI of the node of the phase, over SSH with its
// login and the driver of its kind, answering the questions they ask. The text kept from is
// every output joined with "\n".
func (r *provisionRun) cli(ctx context.Context, s ProvisionStep, sc *scope) (string, error) {
	node := sc.targetOf().node
	if node == nil {
		return "", errors.New("a cli step runs only in the section of a node template")
	}
	if r.p.SSH == nil {
		return "", errors.New("SSH to the nodes is not available on this daemon")
	}
	commands := make([]string, len(s.Commands))
	for i, command := range s.Commands {
		resolved, err := r.resolve(command, sc)
		if err != nil {
			return "", err
		}
		commands[i] = resolved
	}
	answers := make([]terminal.Answer, len(s.Answers))
	for i, a := range s.Answers {
		prompt, err1 := r.resolve(a.Prompt, sc)
		send, err2 := r.resolve(a.Send, sc)
		if err := errors.Join(err1, err2); err != nil {
			return "", err
		}
		answers[i] = terminal.Answer{Prompt: prompt, Send: send}
	}
	seconds := s.Timeout
	if seconds <= 0 {
		seconds = provisionCLITimeout
	}
	runCtx, cancel := context.WithTimeout(ctx, time.Duration(seconds)*r.p.second())
	defer cancel()
	spec := terminal.Spec{
		Method: terminal.MethodSSH, Lab: r.payload.Lab, Node: node.Name, Kind: node.Kind,
		Address: node.Address, Port: 22, Username: node.Username, Password: node.Password,
		ConnectSeconds: min(seconds, int(terminal.DefaultConnectTimeout/time.Second)),
	}
	failed := func(err error) (string, error) {
		if s.AllowFailure && ctx.Err() == nil {
			r.log("  %s (allowed to fail: the sequence goes on)", err)
			return "failed, allowed", nil
		}
		return "", err
	}
	run, err := r.p.SSH.RunAnswering(runCtx, spec, commands, answers)
	if err != nil {
		if ctx.Err() != nil {
			return "", ctx.Err()
		}
		if errors.Is(runCtx.Err(), context.DeadlineExceeded) {
			err = fmt.Errorf("the commands did not finish within %d s: %w", seconds, err)
		}
		return failed(err)
	}
	text := strings.ReplaceAll(strings.Join(run.Outputs, "\n"), "\r\n", "\n")
	if err := r.keep(s.Keep, sc, keepSource{kind: StepCLI, streams: map[string]string{"stdout": strings.TrimSpace(text)}, text: text}); err != nil {
		return failed(err)
	}
	return fmt.Sprintf("%d commands", len(commands)), nil
}

// acceptedBody is how much of the answer to an accepted non-2xx status the log shows.
const acceptedBody = 300

// bodyStart returns the start of an answer for the log: one line, at most acceptedBody characters.
func bodyStart(data []byte) string {
	text := strings.Join(strings.Fields(string(data)), " ")
	if text == "" {
		return "(empty answer)"
	}
	if len(text) > acceptedBody {
		text = text[:acceptedBody] + "..."
	}
	return text
}

// body returns the body of a call and its content type.
func (r *provisionRun) body(s ProvisionStep, sc *scope) ([]byte, string, error) {
	if s.File != "" {
		data := r.files[s.File]
		if s.Field == "" {
			return data, orDefault(s.ContentType, "application/octet-stream"), nil
		}
		var buf bytes.Buffer
		w := multipart.NewWriter(&buf)
		part, err := w.CreateFormFile(s.Field, s.File)
		if err != nil {
			return nil, "", err
		}
		if _, err := part.Write(data); err != nil {
			return nil, "", err
		}
		if err := w.Close(); err != nil {
			return nil, "", err
		}
		return buf.Bytes(), w.FormDataContentType(), nil
	}
	if s.Body == "" {
		return nil, "", nil
	}
	text, err := r.resolve(s.Body, sc)
	if err != nil {
		return nil, "", err
	}
	return []byte(text), orDefault(s.ContentType, "application/json"), nil
}

// Prefixes of a keep source that reads the text of an output.
const (
	keepRegex = "regex:"
	keepXPath = "xpath:"
)

// keepSource is what a step keeps from: the streams of a command (stdout, stderr), the JSON
// answer of a call, and the text regex and xpath read (all the outputs of a cli step, stdout
// of an exec, the body of an answer).
type keepSource struct {
	kind    string
	streams map[string]string
	answer  any
	text    string
}

// keep stores the values a step keeps in the scope of the step. Outside a loop they are also
// returned in the result (and kept for the next run); a secret one is hidden from the log.
func (r *provisionRun) keep(keeps []ProvisionKeep, sc *scope, src keepSource) error {
	for _, k := range keeps {
		var value string
		switch {
		case strings.HasPrefix(k.From, keepRegex) || strings.HasPrefix(k.From, keepXPath):
			found, ok := keepText(src.kind, src.text, k.From)
			if !ok {
				return fmt.Errorf("keep %s: %s found nothing", k.Name, k.From)
			}
			value = found
		case k.From == "stdout" || k.From == "stderr":
			if src.streams == nil {
				return fmt.Errorf("keep %s: %s is only for commands", k.Name, k.From)
			}
			line, err := lastLine(src.streams[k.From])
			if err != nil {
				return fmt.Errorf("keep %s: %s %w", k.Name, k.From, err)
			}
			value = line
		case strings.HasPrefix(k.From, "$"):
			if src.answer == nil {
				return fmt.Errorf("keep %s: the answer has no JSON to read %s from", k.Name, k.From)
			}
			// The path may name a router of the loop: $.items[?name=${router:name}].id.
			path, err := r.resolve(k.From, sc)
			if err != nil {
				return fmt.Errorf("keep %s: %w", k.Name, err)
			}
			found, ok := jsonPath(src.answer, path)
			if !ok {
				return fmt.Errorf("keep %s: %s is not in the answer", k.Name, path)
			}
			value = found
		default:
			return fmt.Errorf("keep %s: unknown source %q (stdout, stderr, a $.path, regex:... or xpath:...)", k.Name, k.From)
		}
		if value == "" {
			return fmt.Errorf("keep %s: %s is empty", k.Name, k.From)
		}
		sc.kept[k.Name] = value
		if k.Secret {
			r.masks = append(r.masks, value)
		}
	}
	return nil
}

// keepText reads a value from the text of an output (tests/rules/keep-text.json, shared with
// NetStudio). source is the step type: cli, exec or http. "regex:<re>" gives group 1 of the
// first match, or the whole match when the expression has no group; "xpath:/a/b" (http only)
// the trimmed text of the first element at that absolute path of an XML answer. false: not
// found (or a source that does not read text).
func keepText(source, text, from string) (string, bool) {
	if expr, ok := strings.CutPrefix(from, keepRegex); ok {
		re, err := regexp.Compile(expr)
		if err != nil {
			return "", false
		}
		match := re.FindStringSubmatch(text)
		switch {
		case match == nil:
			return "", false
		case len(match) > 1:
			return match[1], true
		}
		return match[0], true
	}
	if path, ok := strings.CutPrefix(from, keepXPath); ok && source == StepHTTP {
		return xmlText(text, path)
	}
	return "", false
}

// xpathNames splits an absolute path of element names ("/response/result/key").
func xpathNames(path string) ([]string, bool) {
	rest, ok := strings.CutPrefix(path, "/")
	if !ok || rest == "" {
		return nil, false
	}
	names := strings.Split(rest, "/")
	for _, name := range names {
		if name == "" || strings.ContainsAny(name, "[]@*()=: \t") {
			return nil, false
		}
	}
	return names, true
}

// xmlText returns the text of the first element at path in an XML document (local names,
// the namespaces ignored), the text of its children included, trimmed.
func xmlText(text, path string) (string, bool) {
	names, ok := xpathNames(path)
	if !ok {
		return "", false
	}
	decoder := xml.NewDecoder(strings.NewReader(text))
	decoder.Strict = false
	var stack []string
	depth := 0 // > 0 inside the element found
	var found strings.Builder
	for {
		token, err := decoder.Token()
		if err != nil {
			return "", false // the end of the document (or a broken one) without the element
		}
		switch t := token.(type) {
		case xml.StartElement:
			if depth > 0 {
				depth++
				continue
			}
			stack = append(stack, t.Name.Local)
			if len(stack) == len(names) && slicesEqual(stack, names) {
				depth = 1
			}
		case xml.EndElement:
			if depth > 0 {
				depth--
				if depth == 0 {
					return strings.TrimSpace(found.String()), true
				}
				continue
			}
			if len(stack) > 0 {
				stack = stack[:len(stack)-1]
			}
		case xml.CharData:
			if depth > 0 {
				found.Write(t)
			}
		}
	}
}

func slicesEqual(a, b []string) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}

// jsonPath reads a path from decoded JSON and returns the value as text (a string as it is, a
// number as written, anything else as JSON). A path is $ then steps: .key, [3] (an index) or
// [?key=value] (the first element of a list whose field key is the text value), for instance
// $.id, $.data.items[0].name, $.items[?name=demo_vpn-vrfs].id.
func jsonPath(root any, path string) (string, bool) {
	if !strings.HasPrefix(path, "$") {
		return "", false
	}
	current := root
	rest := path[1:]
	for rest != "" {
		switch rest[0] {
		case '.':
			end := strings.IndexAny(rest[1:], ".[")
			key := rest[1:]
			if end >= 0 {
				key, rest = rest[1:1+end], rest[1+end:]
			} else {
				rest = ""
			}
			object, ok := current.(map[string]any)
			if !ok || key == "" {
				return "", false
			}
			if current, ok = object[key]; !ok {
				return "", false
			}
		case '[':
			end := strings.IndexByte(rest, ']')
			if end < 0 {
				return "", false
			}
			inside := rest[1:end]
			rest = rest[end+1:]
			list, ok := current.([]any)
			if !ok {
				return "", false
			}
			if filter, found := strings.CutPrefix(inside, "?"); found {
				key, want, ok := strings.Cut(filter, "=")
				if !ok || key == "" {
					return "", false
				}
				current = nil
				for _, item := range list {
					if object, isObject := item.(map[string]any); isObject && scalarText(object[key]) == want {
						current = item
						break
					}
				}
				if current == nil {
					return "", false
				}
				continue
			}
			n, err := strconv.Atoi(inside)
			if err != nil || n < 0 || n >= len(list) {
				return "", false
			}
			current = list[n]
		default:
			return "", false
		}
	}
	switch v := current.(type) {
	case string:
		return v, true
	case json.Number:
		return v.String(), true
	case nil:
		return "", false
	default:
		data, err := json.Marshal(v)
		return string(data), err == nil
	}
}

// scalarText is the text of a string or a number of decoded JSON ("" for anything else).
func scalarText(v any) string {
	switch v := v.(type) {
	case string:
		return v
	case json.Number:
		return v.String()
	case float64:
		return strconv.FormatFloat(v, 'f', -1, 64)
	}
	return ""
}

// lastLine returns the last non-empty line of a command output, trimmed: the value a step keeps
// (a tool may write a log line on stdout before its token). A line holding a
// control character other than a tab cannot go in a header or a URL: it is refused with the
// reason. A value of several lines (a PEM, a JSON) is cut to its last line: keep such a value
// from a file or a JSON answer instead.
func lastLine(out string) (string, error) {
	lines := strings.Split(out, "\n")
	for i := len(lines) - 1; i >= 0; i-- {
		line := strings.TrimSpace(lines[i])
		if line == "" {
			continue
		}
		for _, r := range line {
			if unicode.IsControl(r) && r != '\t' {
				return "", fmt.Errorf("holds a control character (%U): not a value to keep", r)
			}
		}
		return line, nil
	}
	return "", nil
}
