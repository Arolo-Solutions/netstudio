// Command netstudio-daemon is the NetStudio daemon of a lab host.
//
//	netstudio-daemon enroll --token <token> [--config <file>] [--state-dir <dir>]
//	netstudio-daemon run [--config <file>] [--state-dir <dir>]
//	netstudio-daemon version
//	netstudio-daemon licenses
//	netstudio-daemon uninstall
//
// Logs are JSON lines on stderr (journald under systemd).
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"log/slog"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"

	"netstudio/daemon/internal/api"
	"netstudio/daemon/internal/clab"
	"netstudio/daemon/internal/config"
	"netstudio/daemon/internal/daemon"
	"netstudio/daemon/internal/docker"
	"netstudio/daemon/internal/facts"
	"netstudio/daemon/internal/jobs"
	"netstudio/daemon/internal/licenses"
	"netstudio/daemon/internal/ports"
	"netstudio/daemon/internal/readiness"
	"netstudio/daemon/internal/terminal"
	"netstudio/daemon/internal/uninstall"
	"netstudio/daemon/internal/version"
)

// Exit codes. exitRevoked lets the systemd unit stop restarting a daemon whose credential
// NetStudio refuses (RestartPreventExitStatus).
const (
	exitOK      = 0
	exitError   = 1
	exitUsage   = 2
	exitRevoked = 3
)

const usage = `usage: netstudio-daemon <command> [flags]

commands:
  enroll --token <token>   trade an enrollment token for the daemon credential
  run                      heartbeat and run the jobs NetStudio queues for this host
  version                  print the daemon and containerlab versions
  licenses                 print the licenses of the third-party software in this binary
  uninstall                stop and remove the daemon: unit, binary, /etc/netstudio-daemon,
                           image downloads and folders of labs no longer on the host

flags of enroll and run:
  --config <file>     configuration file (default /etc/netstudio-daemon/config.yaml)
  --state-dir <dir>   folder of the credential (default /etc/netstudio-daemon/)
`

func main() {
	os.Exit(run(os.Args[1:], os.Stdout, os.Stderr))
}

func run(args []string, stdout, stderr io.Writer) int {
	if len(args) == 0 {
		fmt.Fprint(stderr, usage)
		return exitUsage
	}
	log := slog.New(slog.NewJSONHandler(stderr, nil))
	switch args[0] {
	case "version", "--version":
		fmt.Fprintf(stdout, "netstudio-daemon %s (containerlab %s)\n", version.Daemon, version.Clab)
		return exitOK
	case "licenses":
		fmt.Fprint(stdout, licenses.Text)
		return exitOK
	case "enroll":
		return enrollCommand(args[1:], stderr, log)
	case "run":
		return runCommand(args[1:], stderr, log)
	case "uninstall":
		return uninstallCommand(args[1:], stdout, stderr)
	case "help", "-h", "--help":
		fmt.Fprint(stdout, usage)
		return exitOK
	}
	fmt.Fprintf(stderr, "netstudio-daemon: unknown command %q\n%s", args[0], usage)
	return exitUsage
}

// commonFlags parses --config and --state-dir, plus --token for enroll.
func commonFlags(name string, args []string, stderr io.Writer, withToken bool) (cfgPath, stateDir, token string, ok bool) {
	fs := flag.NewFlagSet(name, flag.ContinueOnError)
	fs.SetOutput(stderr)
	fs.StringVar(&cfgPath, "config", config.DefaultConfigPath, "configuration file")
	fs.StringVar(&stateDir, "state-dir", config.DefaultStateDir, "folder of the credential")
	if withToken {
		fs.StringVar(&token, "token", "", "enrollment token from the host page")
	}
	if err := fs.Parse(args); err != nil {
		return "", "", "", false
	}
	if fs.NArg() > 0 {
		fmt.Fprintf(stderr, "netstudio-daemon %s: unexpected argument %q\n", name, fs.Arg(0))
		return "", "", "", false
	}
	return cfgPath, stateDir, token, true
}

// reporter builds the host report. labs runs the start-up check that lab isolation can work,
// at the first report.
func reporter(dockerClient docker.Client, labs *jobs.Labs, log *slog.Logger) *facts.Collector {
	return &facts.Collector{
		Docker:        dockerClient,
		System:        facts.NewProc(),
		DaemonVersion: version.Daemon,
		ClabVersion:   version.Clab,
		Isolation:     &facts.Isolation{Probe: labs.ProbeIsolation, Log: log},
	}
}

func signalContext() (context.Context, context.CancelFunc) {
	return signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
}

func enrollCommand(args []string, stderr io.Writer, log *slog.Logger) int {
	cfgPath, stateDir, token, ok := commonFlags("enroll", args, stderr, true)
	if !ok {
		return exitUsage
	}
	cfg, err := config.Load(cfgPath)
	if err != nil {
		log.Error("cannot enroll", "error", err)
		return exitError
	}
	ctx, cancel := signalContext()
	defer cancel()
	client := daemon.NewClient(cfg, log, api.Options{})
	dockerClient := docker.NewSocket(docker.DefaultSocket)
	labs := &jobs.Labs{Docker: dockerClient, Firewall: jobs.IPTables{}}
	if _, err := daemon.Enroll(ctx, client, stateDir, token, reporter(dockerClient, labs, log), log); err != nil {
		log.Error("cannot enroll", "error", err)
		return exitError
	}
	return exitOK
}

func runCommand(args []string, stderr io.Writer, log *slog.Logger) int {
	cfgPath, stateDir, _, ok := commonFlags("run", args, stderr, false)
	if !ok {
		return exitUsage
	}
	// First thing, before anything a new binary could fail on: count the start of a binary
	// installed by daemon.upgrade, restore the previous one past the limit.
	bin, binErr := jobs.Executable()
	if binErr == nil && probation(bin, log) {
		return exitError
	}
	cfg, err := config.Load(cfgPath)
	if err != nil {
		log.Error("cannot start", "error", err)
		return exitError
	}
	ctx, cancel := signalContext()
	defer cancel()
	dockerClient := docker.NewSocket(docker.DefaultSocket)
	hostPorts := &ports.Lister{Docker: dockerClient}
	labs := &jobs.Labs{
		Docker:   dockerClient,
		Clab:     clab.Library{},
		Firewall: jobs.IPTables{},
		Ports:    hostPorts,
		SSH:      terminal.SSH{Containers: dockerClient},
		Dir:      filepath.Join(cfg.DataDir, "labs"),
	}
	// No capture survives the daemon: the pcaps a previous run left are of ended sessions.
	capture := terminal.Capture{Docker: dockerClient, Dir: filepath.Join(cfg.DataDir, "captures")}
	if removed := capture.RemoveLeftovers(); removed > 0 {
		log.Info("removed the pcaps a previous run left", "count", removed)
	}
	a := &daemon.Daemon{Config: cfg, StateDir: stateDir, Log: log, Reporter: reporter(dockerClient, labs, log),
		Docker: dockerClient, Ports: hostPorts, Labs: labs, Prober: &readiness.Prober{},
		Terminals: &terminal.Manager{
			SSH:     terminal.SSH{Containers: dockerClient},
			Exec:    terminal.Exec{Docker: dockerClient},
			Console: terminal.Console{Docker: dockerClient},
			Capture: capture,
		}}
	if binErr == nil {
		a.Connected = func() {
			if err := jobs.ConfirmUpgrade(bin); err != nil {
				log.Warn("cannot end the probation of the new daemon", "error", err)
			}
		}
	}
	switch err := a.Run(ctx); {
	case errors.Is(err, daemon.ErrUpgrade):
		cancel()
		return execUpgraded(log)
	case errors.Is(err, daemon.ErrRevoked):
		log.Error(err.Error())
		return exitRevoked
	case err != nil:
		log.Error("daemon failed", "error", err)
		return exitError
	}
	return exitOK
}

// probation counts a start of a binary installed by daemon.upgrade (jobs.CheckUpgrade). It
// returns true when the previous binary was restored: the caller exits non-zero and systemd
// starts it (Restart=on-failure).
func probation(bin string, log *slog.Logger) bool {
	starts, restored, err := jobs.CheckUpgrade(bin)
	switch {
	case restored:
		log.Error("the new daemon did not reach NetStudio in its first starts: the previous binary is "+
			"restored, systemd starts it", "path", bin, "starts", jobs.UpgradeStarts, "error", err)
		return true
	case err != nil:
		log.Warn("cannot read the probation of the daemon binary", "path", bin, "error", err)
	case starts > 0:
		log.Info("new daemon binary on probation until it reaches NetStudio", "start", starts, "of", jobs.UpgradeStarts)
	}
	return false
}

// execve is syscall.Exec, replaced in tests.
var execve = syscall.Exec

// execUpgraded starts the binary daemon.upgrade put in place, in this process (same PID: systemd
// sees no restart). It returns only when the exec fails: the exit code then makes
// systemd start the binary again (Restart=on-failure), which is the new one.
func execUpgraded(log *slog.Logger) int {
	bin, err := jobs.Executable()
	if err != nil {
		log.Error("cannot find the new daemon binary", "error", err)
		return exitError
	}
	argv := append([]string{bin}, os.Args[1:]...)
	log.Info("starting the new daemon binary", "path", bin)
	err = execve(bin, argv, os.Environ())
	log.Error("cannot start the new daemon binary, exiting for systemd to start it", "path", bin, "error", err)
	return exitError
}

// geteuid is os.Geteuid, replaced in tests.
var geteuid = os.Geteuid

// uninstallCommand removes a daemon installed by install/daemon.sh, as root.
func uninstallCommand(args []string, stdout, stderr io.Writer) int {
	if len(args) > 0 {
		fmt.Fprintf(stderr, "netstudio-daemon uninstall: unexpected argument %q\n", args[0])
		return exitUsage
	}
	if geteuid() != 0 {
		fmt.Fprintln(stderr, "netstudio-daemon uninstall: run it as root (sudo netstudio-daemon uninstall)")
		return exitError
	}
	ctx, cancel := signalContext()
	defer cancel()
	// data_dir of config.yaml, read before the configuration folder goes.
	dataDir := config.DefaultDataDir
	if cfg, err := config.Load(config.DefaultConfigPath); err == nil {
		dataDir = cfg.DataDir
	}
	dockerClient := docker.NewSocket(docker.DefaultSocket)
	u := &uninstall.Uninstaller{
		Systemctl: uninstall.RealSystemctl(stdout), Out: stdout, DataDir: dataDir,
		LabsPresent: func(ctx context.Context) (map[string]bool, error) {
			containers, err := dockerClient.ContainerList(ctx, map[string]string{"containerlab": ""})
			if err != nil {
				return nil, err
			}
			labs := map[string]bool{}
			for _, c := range containers {
				labs[c.Labels["containerlab"]] = true
			}
			return labs, nil
		},
	}
	if err := u.Run(ctx); err != nil {
		fmt.Fprintf(stderr, "netstudio-daemon uninstall: %v\n", err)
		return exitError
	}
	return exitOK
}
