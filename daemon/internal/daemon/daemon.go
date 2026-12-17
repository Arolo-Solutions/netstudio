// Package daemon ties the daemon together: enrollment, then the run loop that
// heartbeats, long-polls for jobs and hands them to the dispatcher. A refused credential (401)
// stops everything with ErrRevoked.
package daemon

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/config"
	"netstudio/daemon/internal/docker"
	"netstudio/daemon/internal/inventory"
	"netstudio/daemon/internal/jobs"
	"netstudio/daemon/internal/readiness"
	"netstudio/daemon/internal/terminal"
	"netstudio/daemon/internal/version"
)

// ErrUpgrade ends Run once daemon.upgrade swapped the binary and posted its result: the caller
// starts the new binary in place (main execs it).
var ErrUpgrade = errors.New("the daemon binary was replaced: starting the new one")

// ErrRevoked ends Run when NetStudio refuses the credential.
var ErrRevoked = errors.New("NetStudio refused the daemon credential (daemon revoked or host deleted): " +
	"the daemon stops; install it again with a new enrollment token from the host page")

// Defaults of the run loop.
const (
	// DefaultHeartbeat is used when the credential file has no interval.
	DefaultHeartbeat = 15 * time.Second
	// InsecureWarning is how often a plain HTTP server URL is logged again.
	InsecureWarning = time.Hour
	// DefaultInventory is how often the inventory is sent without a reason.
	DefaultInventory = 5 * time.Minute
	// DefaultUpgradeDrain bounds the wait for the running jobs once the binary is swapped:
	// heartbeats go on meanwhile; past it the jobs are stopped. It stays below the
	// 2 minutes NetStudio waits for the report of the new daemon.
	DefaultUpgradeDrain = 90 * time.Second
	// DefaultUpgradeStop bounds the stop that follows (loops, cancelled jobs, their results):
	// past it the new binary starts anyway, as a hung handler would hold the daemon with no
	// heartbeat.
	DefaultUpgradeStop = 45 * time.Second
)

// drainTick spaces the checks of the running jobs before an upgrade restart.
const drainTick = 100 * time.Millisecond

// Daemon runs one enrolled daemon.
type Daemon struct {
	Config   config.Config
	StateDir string
	Log      *slog.Logger
	// Reporter gives the versions and facts (facts.Collector).
	Reporter jobs.Reporter
	// Docker is the Docker Engine of the host: image jobs and the inventory. Without it the
	// daemon runs host.facts only.
	Docker docker.Client
	// Labs runs the lab and volume jobs; nil leaves them unhandled.
	Labs *jobs.Labs
	// Ports lists the host ports in use for the inventory; nil sends none.
	Ports inventory.PortLister

	// PollWait is the long-poll wait in seconds (default api.MaxWait).
	PollWait int
	// Heartbeat overrides the interval of the credential file.
	Heartbeat time.Duration
	// Backoff spaces the long-polls after an error (default api.DefaultBackoff).
	Backoff api.Backoff
	// Inventory is the interval of the inventory (default DefaultInventory); it is also sent
	// at start and after each job that changes what is on the host.
	Inventory time.Duration
	// Stats is the interval of the resource use report (default DefaultStats).
	Stats time.Duration
	// Images tunes the image handlers before they run (tests shorten the download retries).
	Images func(*jobs.Images)
	// Prober probes port 22 of the running lab nodes for the inventory and the readiness
	// report; nil probes none.
	Prober inventory.SSHProber
	// Readiness is the interval of the readiness report while a node is not ready (default
	// readiness.Interval).
	Readiness time.Duration
	// Builds, when set, adjusts the build handler before the daemon registers it (tests).
	Builds func(*jobs.Builds)
	// Terminals runs the web terminals of the nodes; nil leaves terminal.session
	// jobs unhandled. Its Relay and Log are set by Run.
	Terminals *terminal.Manager
	// Upgrade, when set, adjusts the daemon.upgrade handler before the daemon registers it
	// (tests set the binary and the version check).
	Upgrade func(*jobs.Upgrader)
	// UpgradeDrain and UpgradeStop bound the restart after an upgrade (defaults above).
	UpgradeDrain time.Duration
	UpgradeStop  time.Duration
	// Handlers, when set, registers more handlers (tests).
	Handlers func(*jobs.Dispatcher)
	// Connected, when set, is called once, after the first heartbeat NetStudio took: main ends
	// the probation of a binary installed by daemon.upgrade there.
	Connected func()
	connected sync.Once

	// inventoryNow asks the inventory loop to send one now.
	inventoryNow chan struct{}
	// collector reads the inventory and the readiness report; tracker tells whether a node
	// is not ready yet (fast cadence), set by both loops.
	collector *inventory.Collector
	tracker   readiness.Tracker
	pending   atomic.Bool
	// ClientOptions are passed to the API client (tests shorten the retries).
	ClientOptions api.Options
}

// NewClient returns the API client of cfg, which logs when NetStudio asks for a newer daemon.
func NewClient(cfg config.Config, log *slog.Logger, opts api.Options) *api.Client {
	opts.UserAgent = "netstudio-daemon/" + version.Daemon
	if opts.HTTPClient == nil {
		// Trusts the ca_file certificates too when it is set; nil keeps the API default.
		opts.HTTPClient = cfg.HTTPClient()
	}
	opts.OnVersions = func(v api.Versions) {
		log.Info("NetStudio versions", "server", v.Server, "min_daemon", v.MinDaemon, "daemon", version.Daemon)
		if v.MinDaemon != "" && olderThan(version.Daemon, v.MinDaemon) {
			log.Warn("this daemon is older than the minimum NetStudio accepts: update it with the "+
				"command on the host page", "daemon", version.Daemon, "min_daemon", v.MinDaemon)
		}
	}
	return api.New(cfg.ServerURL, opts)
}

// Enroll trades the enrollment token for the daemon credential and saves it in stateDir.
// A credential already there is replaced: a new token means a new installation.
func Enroll(ctx context.Context, client *api.Client, stateDir, token string, reporter jobs.Reporter, log *slog.Logger) (config.Credentials, error) {
	token = strings.TrimSpace(token)
	if token == "" {
		return config.Credentials{}, errors.New("no enrollment token: pass --token <token> from the host page")
	}
	resp, err := client.Enroll(ctx, api.EnrollRequest{Token: token, Report: reporter.Report(ctx)})
	if err != nil {
		var apiErr *api.Error
		if errors.As(err, &apiErr) && apiErr.Code == api.CodeTokenInvalid {
			return config.Credentials{}, fmt.Errorf("enrollment refused: %s", apiErr.Message)
		}
		return config.Credentials{}, fmt.Errorf("enrollment failed: %w", err)
	}
	cred := config.Credentials{
		DaemonID:          resp.DaemonID,
		Secret:            resp.Secret,
		HostID:            resp.Host.ID,
		HostName:          resp.Host.Name,
		HeartbeatInterval: resp.HeartbeatInterval,
		EnrolledAt:        time.Now().UTC().Truncate(time.Second),
	}
	if err := config.SaveCredentials(stateDir, cred); err != nil {
		return config.Credentials{}, fmt.Errorf("enrolled as daemon %d, but %w", cred.DaemonID, err)
	}
	log.Info("enrolled", "daemon", cred.DaemonID, "host", cred.HostName, "host_id", cred.HostID,
		"credentials", config.CredentialsPath(stateDir))
	return cred, nil
}

// Run heartbeats and runs jobs until ctx ends (nil) or NetStudio refuses the credential
// (ErrRevoked). Running jobs are waited for before it returns.
func (a *Daemon) Run(ctx context.Context) error {
	cred, err := config.LoadCredentials(a.StateDir)
	if err != nil {
		return err
	}
	a.defaults(cred)
	client := NewClient(a.Config, a.Log, a.ClientOptions)
	client.SetCredential(&api.Credential{DaemonID: cred.DaemonID, Secret: cred.Secret})

	ctx, stop := context.WithCancelCause(ctx)
	defer stop(nil)
	revoke := func(err error) {
		a.Log.Error("credential refused", "error", err)
		stop(ErrRevoked)
	}

	dispatcher := jobs.NewDispatcher(client, a.Log)
	dispatcher.OnUnauthorized = revoke
	dispatcher.Register(jobs.HostFacts, jobs.HostFactsHandler(a.Reporter))
	upgrader := &jobs.Upgrader{API: client}
	if a.Upgrade != nil {
		a.Upgrade(upgrader)
	}
	dispatcher.Register(jobs.DaemonUpgrade, upgrader.Run)
	if a.Docker != nil {
		images := jobs.NewImages(a.Docker, client, filepath.Join(a.Config.DataDir, "images"))
		if a.Images != nil {
			a.Images(images)
		}
		dispatcher.Register(jobs.ImagesEnsure, images.Ensure)
		dispatcher.Register(jobs.ImagesRemove, images.Remove)
		if disk, ok := a.Docker.(jobs.DiskDocker); ok {
			prune := jobs.NewPrune(disk)
			dispatcher.Register(jobs.HostDiskUsage, prune.Usage)
			dispatcher.Register(jobs.HostPrune, prune.Prune)
		}
		if tools, ok := a.Docker.(jobs.ProvisionDocker); ok {
			provisioner := jobs.NewProvisioner(tools)
			// The cli steps of the node phases sign in to the nodes as Run command does.
			provisioner.SSH = terminal.SSH{}
			if a.Labs != nil {
				if ssh, ok := a.Labs.SSH.(jobs.ProvisionSSH); ok {
					provisioner.SSH = ssh
				}
			}
			provisioner.Register(dispatcher)
		}
		if builder, ok := a.Docker.(jobs.BuildDocker); ok {
			builds := jobs.NewBuilds(builder, client, filepath.Join(a.Config.DataDir, "builds"))
			if a.Builds != nil {
				a.Builds(builds)
			}
			dispatcher.Register(jobs.ImageBuild, builds.Build)
		}
		if volumes, ok := a.Docker.(jobs.VolumeDocker); ok {
			// The volumes of a lab moved to another host.
			moves := jobs.NewVolumeMoves(volumes, client, filepath.Join(a.Config.DataDir, "volume-moves"))
			moves.Sweep()
			dispatcher.Register(jobs.VolumeExport, moves.Export)
			dispatcher.Register(jobs.VolumeImport, moves.Import)
		}
	}
	// "Refresh" (host.facts), the image, lab and volume jobs change what NetStudio should
	// know: the inventory follows them (on demand).
	upgraded := make(chan struct{}, 1)
	dispatcher.OnEnded = func(job api.Job) {
		// The binary is swapped and the result sent, delivered or not: the new binary must
		// start, or a later systemd restart would start it unannounced.
		if job.Type == jobs.DaemonUpgrade && upgrader.TakeReady() {
			select {
			case upgraded <- struct{}{}:
			default:
			}
		}
	}
	dispatcher.OnDone = func(job api.Job) {
		if inventoryAfter(job.Type) {
			a.InventoryNow()
		}
	}
	if a.Labs != nil {
		a.Labs.Register(dispatcher)
	}
	if a.Terminals != nil {
		a.Terminals.Relay = client
		a.Terminals.Log = a.Log.With("component", "terminal")
		a.Terminals.Start(ctx)
		terminals := a.Terminals
		dispatcher.Register(jobs.TerminalSession, func(ctx context.Context, job api.Job, out jobs.Output) (any, error) {
			return terminals.Run(ctx, job.Payload, out)
		})
	}
	if a.Handlers != nil {
		a.Handlers(dispatcher)
	}

	a.Log.Info("daemon started", "version", version.Daemon, "clab", version.Clab, "server", a.Config.ServerURL,
		"daemon_id", cred.DaemonID, "host", cred.HostName, "jobs", dispatcher.Types())

	var wg, polling sync.WaitGroup
	for _, loop := range []func(context.Context, *api.Client, *jobs.Dispatcher, func(error)){
		a.heartbeatLoop, a.insecureLoop, a.inventoryLoop, a.statsLoop, a.readinessLoop,
	} {
		wg.Add(1)
		go func() {
			defer wg.Done()
			loop(ctx, client, dispatcher, revoke)
		}()
	}
	// The long-poll has its own context: an upgrade stops it first, jobs keep running.
	pollCtx, stopPoll := context.WithCancel(ctx)
	defer stopPoll()
	wg.Add(1)
	polling.Add(1)
	go func() {
		defer wg.Done()
		defer polling.Done()
		a.pollLoop(pollCtx, ctx, client, dispatcher, revoke)
	}()
	select {
	case <-ctx.Done():
	case <-upgraded:
		a.drain(ctx, stopPoll, &polling, dispatcher)
		stop(ErrUpgrade)
	}

	if cause := context.Cause(ctx); errors.Is(cause, ErrRevoked) {
		wg.Wait()
		dispatcher.Wait()
		return ErrRevoked
	} else if errors.Is(cause, ErrUpgrade) {
		a.waitBounded(&wg, dispatcher)
		a.Log.Info("daemon stopped for its upgrade")
		return ErrUpgrade
	}
	wg.Wait()
	dispatcher.Wait()
	a.Log.Info("daemon stopped")
	return nil
}

func (a *Daemon) defaults(cred config.Credentials) {
	if a.PollWait <= 0 {
		a.PollWait = api.MaxWait
	}
	if a.Heartbeat <= 0 {
		a.Heartbeat = DefaultHeartbeat
		if cred.HeartbeatInterval > 0 {
			a.Heartbeat = time.Duration(cred.HeartbeatInterval) * time.Second
		}
	}
	if a.Backoff == (api.Backoff{}) {
		a.Backoff = api.DefaultBackoff
	}
	if a.Inventory <= 0 {
		a.Inventory = DefaultInventory
	}
	if a.Config.DataDir == "" {
		a.Config.DataDir = config.DefaultDataDir
	}
	if a.Readiness <= 0 {
		a.Readiness = readiness.Interval
	}
	if a.UpgradeDrain <= 0 {
		a.UpgradeDrain = DefaultUpgradeDrain
	}
	if a.UpgradeStop <= 0 {
		a.UpgradeStop = DefaultUpgradeStop
	}
	a.inventoryNow = make(chan struct{}, 1)
	if a.Docker != nil {
		a.collector = &inventory.Collector{Docker: a.Docker, Ports: a.Ports, Prober: a.Prober}
		if a.Labs != nil && a.Labs.Firewall != nil {
			a.collector.Rules = a.Labs.Firewall
		}
		if labs, ok := a.Docker.(inventory.LabSource); ok {
			a.collector.Labs = labs
		}
	}
}

// drain runs between the swap of the binary and the restart: no new job is taken,
// the running ones end on their own, for up to UpgradeDrain. Web terminals and captures are
// not waited for: the restart cuts them (NetStudio asked for it).
func (a *Daemon) drain(ctx context.Context, stopPoll func(), polling *sync.WaitGroup, d *jobs.Dispatcher) {
	a.Log.Info("daemon binary replaced: no new job is taken, waiting for the running ones")
	stopPoll()
	polling.Wait()
	deadline := time.Now().Add(a.UpgradeDrain)
	tick := time.NewTicker(drainTick)
	defer tick.Stop()
	for {
		busy := d.Busy(jobs.TerminalSession, jobs.DaemonUpgrade)
		if busy == 0 {
			a.Log.Info("no job running, restarting")
			return
		}
		if time.Now().After(deadline) {
			a.Log.Warn("jobs still running after the upgrade wait: stopping them and restarting",
				"jobs", busy, "waited", a.UpgradeDrain.String())
			return
		}
		select {
		case <-ctx.Done():
			return
		case <-tick.C:
		}
	}
}

// waitBounded waits for the loops and the jobs to end after an upgrade stop, for up to
// UpgradeStop: a handler that ignores its context (a cleanup, a hung call) must not keep a
// process with no heartbeat; the exec of the new binary ends it.
func (a *Daemon) waitBounded(loops *sync.WaitGroup, d *jobs.Dispatcher) {
	done := make(chan struct{})
	go func() {
		loops.Wait()
		d.Wait()
		close(done)
	}()
	timer := time.NewTimer(a.UpgradeStop)
	defer timer.Stop()
	select {
	case <-done:
	case <-timer.C:
		a.Log.Warn("jobs did not stop in time: starting the new binary anyway",
			"jobs", d.Busy(), "waited", a.UpgradeStop.String())
	}
}

// inventoryAfter says whether a job of type t changes what the inventory reports (images,
// containers and their ids, volumes), so that an inventory is sent when it ends.
func inventoryAfter(t string) bool {
	switch t {
	case jobs.HostFacts, jobs.ImagesEnsure, jobs.ImagesRemove, jobs.LabDeploy, jobs.LabDestroy,
		jobs.LabStopNodes, jobs.LabStartNodes, jobs.NodeRestart, jobs.VolumesRemove, jobs.HostPrune,
		jobs.ImageBuild, jobs.LabRecreateNodes, jobs.LabDestroyUnmanaged, jobs.ToolProvision:
		return true
	}
	return false
}

// InventoryNow asks for an inventory as soon as possible; asks made while one is pending
// are merged.
func (a *Daemon) InventoryNow() {
	select {
	case a.inventoryNow <- struct{}{}:
	default:
	}
}

// inventoryLoop sends the inventory at start, every interval and when asked. When
// Docker does not answer nothing is sent: an empty list would mark every image absent.
func (a *Daemon) inventoryLoop(ctx context.Context, client *api.Client, _ *jobs.Dispatcher, revoke func(error)) {
	if a.collector == nil {
		return
	}
	ticker := time.NewTicker(a.Inventory)
	defer ticker.Stop()
	for {
		inv, err := a.collector.Collect(ctx)
		if err == nil {
			a.pending.Store(a.tracker.Pending(inventory.InventoryNodes(inv.Containers)))
		}
		switch {
		case err != nil && ctx.Err() == nil:
			a.Log.Warn("inventory not sent", "error", err)
		case err == nil:
			err = client.SendInventory(ctx, inv)
			switch {
			case api.IsUnauthorized(err):
				revoke(err)
				return
			case err != nil && ctx.Err() == nil:
				a.Log.Warn("inventory not sent", "error", err)
			case err == nil:
				a.Log.Info("inventory sent", "images", len(inv.Images), "labs", len(inv.Labs),
					"containers", len(inv.Containers), "volumes", len(inv.Volumes), "ports", len(inv.Ports))
			}
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		case <-a.inventoryNow:
		}
	}
}

// heartbeatLoop sends a heartbeat now, then every interval.
func (a *Daemon) heartbeatLoop(ctx context.Context, client *api.Client, d *jobs.Dispatcher, revoke func(error)) {
	ticker := time.NewTicker(a.Heartbeat)
	defer ticker.Stop()
	for {
		req := api.HeartbeatRequest{Report: a.Reporter.Report(ctx), Jobs: d.Running(), JobTypes: d.Types()}
		resp, err := client.Heartbeat(ctx, req)
		switch {
		case api.IsUnauthorized(err):
			revoke(err)
			return
		case err != nil && ctx.Err() == nil:
			a.Log.Warn("heartbeat failed", "error", err)
		case err == nil:
			a.Log.Debug("heartbeat", "host_status", resp.HostStatus, "jobs", len(req.Jobs))
			if a.Connected != nil {
				a.connected.Do(a.Connected)
			}
			if len(resp.CancelJobs) > 0 {
				a.Log.Warn("NetStudio ended these running jobs: stopping them", "jobs", resp.CancelJobs)
				d.Cancel(resp.CancelJobs)
			}
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

// pollLoop long-polls for jobs and starts each one; errors back off. ctx ends the long-poll;
// the jobs run under jobCtx, so that ending the long-poll (an upgrade) does not stop them.
func (a *Daemon) pollLoop(ctx, jobCtx context.Context, client *api.Client, d *jobs.Dispatcher, revoke func(error)) {
	failures := 0
	for ctx.Err() == nil {
		job, err := client.NextJob(ctx, a.PollWait)
		if err != nil {
			if api.IsUnauthorized(err) {
				revoke(err)
				return
			}
			if ctx.Err() != nil {
				return
			}
			delay := a.Backoff.Delay(failures)
			failures++
			a.Log.Warn("job long-poll failed", "error", err, "retry_in", delay.Round(time.Millisecond).String())
			if api.Sleep(ctx, delay) != nil {
				return
			}
			continue
		}
		failures = 0
		if job != nil && ctx.Err() == nil {
			a.Log.Info("job received", "job", job.ID, "type", job.Type, "operation", job.OperationID)
			select {
			case <-d.Start(jobCtx, *job):
			case <-ctx.Done():
				return
			}
		}
	}
}

// insecureLoop logs at start-up and every hour that the server is plain HTTP.
func (a *Daemon) insecureLoop(ctx context.Context, _ *api.Client, _ *jobs.Dispatcher, _ func(error)) {
	if !a.Config.Insecure() {
		return
	}
	ticker := time.NewTicker(InsecureWarning)
	defer ticker.Stop()
	for {
		a.Log.Warn("the NetStudio server is reached over plain HTTP: development only, the "+
			"credential travels in clear", "server", a.Config.ServerURL)
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

// olderThan compares dotted versions ("0.1.0" < "0.10.0"); a part that is not a number
// compares as 0, and a pre-release suffix ("1.2.0-rc1") is ignored.
func olderThan(v, minimum string) bool {
	a, b := versionParts(v), versionParts(minimum)
	for i := 0; i < max(len(a), len(b)); i++ {
		var x, y int
		if i < len(a) {
			x = a[i]
		}
		if i < len(b) {
			y = b[i]
		}
		if x != y {
			return x < y
		}
	}
	return false
}

func versionParts(v string) []int {
	v = strings.TrimPrefix(v, "v")
	if i := strings.IndexAny(v, "-+"); i >= 0 {
		v = v[:i]
	}
	var parts []int
	for _, p := range strings.Split(v, ".") {
		n, _ := strconv.Atoi(p)
		parts = append(parts, n)
	}
	return parts
}
